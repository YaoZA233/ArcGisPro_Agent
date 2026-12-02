"""Batch-3 cartography: build a layout project and export it through allowlisted arcpy.mp calls.

Every call shape here was verified against the local ArcGIS Pro 3.5.2 runtime (docs/validation.md):
the Blank.aprx shipped inside the install, createLayout/createMapFrame/createMapSurroundElement,
the CIM title element and Layout.export all work without any Pro UI, while georeferenceMapFrame,
worldFile and per-format colour modes were refused by the runtime and are therefore not offered.
The user's own project is only ever opened read-only: this module saves nothing back to it.
"""
from __future__ import annotations

import math
import shutil
import uuid
from pathlib import Path

from .analysis_tools import RASTER_TYPES
from .catalog import EXPORT_EXTENSIONS, LAYOUT_STYLES, PAGE_SIZES
from .gis_tools import check_dataset
from .output_files import publish_new_file as _publish
from .symbology import apply_label, apply_renderer, plan_style, validate_label_spec

CARTOGRAPHY_TOOLS = frozenset({"build_layout", "export_layout"})
BLANK_TEMPLATE = Path("Resources") / "ArcToolBox" / "Services" / "routingservices" / "data" / "Blank.aprx"
SURROUND_TYPES = {"LEGEND": "LEGEND", "NORTH_ARROW": "NORTH_ARROW", "SCALE_BAR": "SCALE_BAR",
                  "DUAL_SCALE_BAR": "DUAL_SCALE_BAR"}
# Element names are what the user sees in Pro and in export_layout's element list, so they are kept Chinese.
ELEMENT_LABELS = {"LEGEND": "图例", "NORTH_ARROW": "指北针", "SCALE_BAR": "比例尺", "DUAL_SCALE_BAR": "双比例尺"}
DEFAULT_ELEMENTS = ["LEGEND", "NORTH_ARROW", "SCALE_BAR"]
MARGIN, TITLE_BAND, SIDE_BAND = 12.0, 16.0, 62.0


def _page(arguments):
    short, long_side = PAGE_SIZES[arguments.get("page_size", "A4")]
    return (long_side, short) if arguments.get("orientation", "LANDSCAPE") == "LANDSCAPE" else (short, long_side)


def _target(folder, name, suffix):
    path = folder.resolve() / "cartography" / f"{name}.{suffix}"
    if path.exists():
        raise ValueError(f"输出已存在，禁止覆盖：{path}")
    return path


def _reserve(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _staged(path, token):
    """Write to a unique sibling until the result is complete."""
    return path.with_name(f"{path.stem}.{token}{path.suffix}")


def _blank_template(arcpy):
    template = Path(arcpy.GetInstallInfo()["InstallDir"]) / BLANK_TEMPLATE
    if not template.is_file():
        raise ValueError(f"本机 ArcGIS Pro 安装中找不到空白工程模板，出图工具未执行：{template}")
    return template


def _rect(arcpy, left, bottom, width, height):
    return arcpy.Polygon(arcpy.Array([arcpy.Point(left, bottom), arcpy.Point(left + width, bottom),
                                      arcpy.Point(left + width, bottom + height), arcpy.Point(left, bottom + height),
                                      arcpy.Point(left, bottom)]))


def _map_layer(arcpy, dataset):
    """Reject anything without geometry: a table would render an empty map frame."""
    desc = check_dataset(arcpy, dataset)
    if getattr(desc, "shapeType", None):
        return desc
    if desc.dataType in RASTER_TYPES:
        return desc
    raise ValueError(f"{dataset} 是 {desc.dataType}，没有几何，无法作为出图图层；请先转成要素类或栅格。")


def _require_degree_box(reference, box):
    """Refuse metre numbers on a geographic layer before the camera is set.

    A geographic map frame takes its extent in degrees, so a box of projected coordinates would land
    outside the world and export an empty sheet with no error at all.
    """
    if reference.type != "Geographic":
        return
    bounds = {"x": (-180.0, 180.0), "y": (-90.0, 90.0)}
    for axis, (low, high) in bounds.items():
        for key in (f"{axis}min", f"{axis}max"):
            if not low <= box[key] <= high:
                raise ValueError(f"图层坐标系「{reference.name}」是地理坐标系，extent 要用经纬度给出（经度 ±180、"
                                 f"纬度 ±90），而 {key}={box[key]:g} 超出了该范围，疑似投影坐标（米）。"
                                 f"请改给经纬度，或先用 project 工具把数据转成投影坐标系再出图。")


def _sr_advice(entries, verb):
    """project wraps management.Project, which accepts feature classes only, so a raster layer needs a
    different pointer than a vector one."""
    if any(desc.dataType in RASTER_TYPES for _, desc in entries):
        return f"栅格请先在 ArcGIS Pro 中用 Project Raster {verb}（本项目的 project 工具只支持要素类）"
    return f"请先用 project 工具{verb}"


def _camera_extent(arcpy, arguments, prepared):
    """Union the layer extents and return the spatial reference the camera must use.

    camera.setExtent() reads its numbers in the *map's* coordinate system, and Pro gives an empty map
    the coordinate system of the first layer added (verified on 3.5.2), so the extent and the data
    reference are handed to the caller together and re-checked against the map after the layers land.
    """
    codes, edges = {}, [None, None, None, None]
    for dataset, desc in prepared:
        reference = desc.spatialReference
        if (reference.name or "").lower() == "unknown" or (not reference.factoryCode and (reference.name or "") == ""):
            raise ValueError(f"{dataset} 的坐标系未知，无法确定出图范围单位；{_sr_advice([(dataset, desc)], '赋予合法坐标系')}。")
        codes[reference.factoryCode or reference.name] = (dataset, reference)
        if "extent" not in arguments:
            box = getattr(desc, "extent", None)
            values = [getattr(box, key, None) for key in ("XMin", "YMin", "XMax", "YMax")]
            if (any(type(value) not in (int, float) or not math.isfinite(value) for value in values)
                    or values[0] > values[2] or values[1] > values[3]):
                raise ValueError(f"{dataset} 的数据范围无效或为空，无法自动确定出图范围；请检查数据，或显式提供有效 extent。")
            for index, value in enumerate(values):
                edges[index] = value if edges[index] is None else (min if index < 2 else max)(edges[index], value)
    if len(codes) > 1:
        raise ValueError(f"各图层坐标系不一致，无法确定出图范围；{_sr_advice(prepared, '统一坐标系')}。显式 extent 也不能代替统一坐标系。")
    reference = next(iter(code[1] for code in codes.values()))
    if "extent" in arguments:
        box = arguments["extent"]
        _require_degree_box(reference, box)
        return arcpy.Extent(box["xmin"], box["ymin"], box["xmax"], box["ymax"]), reference, "requested"
    if edges[0] == edges[2] or edges[1] == edges[3]:
        raise ValueError("图层范围的宽度或高度为零（例如单点或水平线），无法自动确定地图比例尺；请显式提供有宽度和高度的 extent。")
    return arcpy.Extent(*edges), reference, "data_extent"


def _layout_metrics(arguments, elements):
    style_name = arguments.get("layout_style", "STANDARD")
    if style_name not in LAYOUT_STYLES:
        raise ValueError(f"未知版式：{style_name}；可用版式：{', '.join(sorted(LAYOUT_STYLES))}。")
    metrics = dict(LAYOUT_STYLES[style_name])
    layout_type = metrics.get("type", "SIDE_COLUMN")
    if layout_type == "SIDE_COLUMN":
        # A legend needs a dedicated column.  Other surrounds share the map frame and do not
        # reduce its width, preserving the previous contract for elements without LEGEND.
        metrics["side_band"] = metrics["side_band"] if "LEGEND" in elements else 0.0
        metrics["bottom_band"] = 0.0
    elif layout_type == "BOTTOM_PANEL":
        metrics["side_band"] = 0.0
        metrics["bottom_band"] = metrics.get("bottom_band", 34.0) if elements else 0.0
    else:  # INSET
        metrics["side_band"] = 0.0
        metrics["bottom_band"] = 0.0
    return style_name, metrics


def _requested_extent_notes(arguments, prepared, requested):
    """Compare only known, ordered bounds; this is not a rendered-content check."""
    if "extent" not in arguments:
        return []
    valid_count, unknown_count, overlaps = 0, 0, 0
    for _, desc in prepared:
        try:
            extent = getattr(desc, "extent", None)
            values = [getattr(extent, key, None) for key in ("XMin", "YMin", "XMax", "YMax")]
        except (RuntimeError, ValueError, AttributeError):
            unknown_count += 1
            continue
        if (any(type(value) not in (int, float) or not math.isfinite(value) for value in values)
                or values[0] > values[2] or values[1] > values[3]):
            unknown_count += 1
            continue
        valid_count += 1
        if (values[0] <= requested.XMax and values[2] >= requested.XMin
                and values[1] <= requested.YMax and values[3] >= requested.YMin):
            overlaps += 1
    notes = []
    if valid_count and not overlaps:
        notes.append("指定范围与所有可读取图层的数据外包范围不相交；请核对范围和坐标系，并检查实际成图。")
    if unknown_count:
        notes.append(f"有 {unknown_count} 个图层的数据范围无法读取或无效，无法完整检查指定范围是否覆盖数据。")
    return notes


def _review_notes(arguments, elements, reference, metrics, width):
    """Flag checks that cannot be established from layout generation alone."""
    notes = ["请检查图例分类、符号及标注的可读性、遮挡和数据表达是否正确。",
             "公开发布前请核查适用的地图审核、底图和数据许可要求；本工具不判断合规性。"]
    notes.append("请核实数据来源、数据日期和编制信息是否完整、准确；可通过副标题提供，本工具不验证其内容。")
    if "LEGEND" not in elements:
        notes.append("未放置图例；请确认地图符号是否无需解释。")
    if not any(item in elements for item in ("SCALE_BAR", "DUAL_SCALE_BAR")):
        notes.append("未放置比例尺；请根据地图用途决定是否补充。")
    else:
        notes.append("请核查比例尺的单位、数值和适用范围；地图投影及范围可能导致比例尺随位置变化。")
    if "NORTH_ARROW" in elements:
        notes.append("请核查指北针指向、关联图幅及北方向类型是否符合地图用途。")
    if reference.type == "Geographic":
        notes.append("地图使用地理坐标系；请结合区域和用途检查投影与比例尺的适用性。")
    if metrics.get("type") == "INSET" or (not metrics.get("side_band") and elements and metrics.get("type") == "SIDE_COLUMN"):
        notes.append("整饰元素位于地图内部，请人工检查是否遮挡重要内容。")
    band_width = width - 2 * metrics["margin"] - metrics.get("side_band", 0.0)
    if band_width * 2.3 / max(len(arguments["title"]), 8) < 12.0:
        notes.append("图名较长，可能超出标题框；请缩短图名或调整页面。")
    return notes


def _add_title(arcpy, layout, text, width, height, band_width, metrics, subtitle=None):
    """arcpy.mp has no createTextElement; the verified 3.5.2 path is the CIM definition."""
    definition = layout.getDefinition("V3")
    graphic = arcpy.cim.CIMParagraphTextGraphic()
    graphic.text = text
    symbol = arcpy.cim.CIMTextSymbol()
    symbol.fontFamilyName = "微软雅黑"
    # CIMTextSymbol uses ``height`` (points), not the dynamic ``fontSize`` attribute.
    # Keep long Chinese titles inside the title band while retaining a visible hierarchy.
    # Approximate one CJK glyph by one em and convert the available millimetres to points;
    # this keeps long titles readable without letting them run beyond the map column.
    fit_size = band_width * 2.3 / max(len(text), 8)
    symbol.height = min(metrics["title_size"], max(12.0, fit_size))
    symbol.fontStyleName = "Bold"
    alignment = getattr(arcpy.cim, "HorizontalAlignment", None)
    symbol.horizontalAlignment = getattr(alignment, "Center", "Center")
    # 颜色必须写进 values：red=/green=/blue= 关键字会被静默忽略，
    # 现在的黑色只是 values 未设置时的默认值碰巧撞对的。
    title_color = arcpy.cim.CIMRGBColor()
    title_color.values = [0, 0, 0, 100]
    symbol.color = title_color
    # A fresh CIMSymbolReference around this text symbol crashes Pro 3.5.2 during Layout.export.
    graphic.symbol = symbol

    margin = metrics["margin"]
    title_band = metrics["title_band"]

    if subtitle:
        title_h = max(6.0, (title_band - 4.0) * 0.58)
        sub_h = max(4.0, (title_band - 4.0) * 0.38)
        graphic.shape = _rect(arcpy, margin, height - margin - title_band + sub_h, band_width, title_h)
    else:
        graphic.shape = _rect(arcpy, margin, height - margin - title_band,
                               band_width, max(6.0, title_band - 4.0))

    element = arcpy.cim.CIMGraphicElement()
    element.name = "图名"
    element.graphic = graphic
    definition.elements.append(element)

    if subtitle:
        sub_graphic = arcpy.cim.CIMParagraphTextGraphic()
        sub_graphic.text = subtitle
        sub_symbol = arcpy.cim.CIMTextSymbol()
        sub_symbol.fontFamilyName = "微软雅黑"
        sub_symbol.height = max(8.0, min(metrics["title_size"] * 0.45, 11.0))
        sub_symbol.fontStyleName = "Regular"
        sub_symbol.horizontalAlignment = getattr(alignment, "Center", "Center")
        sub_color = arcpy.cim.CIMRGBColor()
        sub_color.values = [80, 80, 80, 100]
        sub_symbol.color = sub_color
        sub_graphic.symbol = sub_symbol
        sub_graphic.shape = _rect(arcpy, margin, height - margin - title_band,
                                  band_width, max(4.0, (title_band - 4.0) * 0.38))
        sub_element = arcpy.cim.CIMGraphicElement()
        sub_element.name = "副标题"
        sub_element.graphic = sub_graphic
        definition.elements.append(sub_element)

    layout.setDefinition(definition)


def _fill_layout(arcpy, project_path, arguments, prepared, extent, reference, width, height,
                 elements, plans, label_plans, metrics):
    project = arcpy.mp.ArcGISProject(str(project_path))
    map_object = layout = frame = camera = None
    try:
        map_object = project.listMaps()[0]
        layers = []
        by_dataset = {dataset: plan for dataset, plan in plans}
        labels_by_dataset = {dataset: label for dataset, label in label_plans}
        for dataset, _ in prepared:
            layer = map_object.addDataFromPath(dataset)
            if layer is None:
                raise ValueError(f"ArcGIS 无法把 {dataset} 加入地图，出图未执行；请用 describe 检查该数据。")
            # 只对有样式或有标注的图层做 CIM 往返；其余图层保持改动前的行为与开销。
            if dataset in by_dataset or dataset in labels_by_dataset:
                definition = layer.getDefinition("V3")
                if dataset in by_dataset:
                    apply_renderer(arcpy, definition, by_dataset[dataset])
                if dataset in labels_by_dataset:
                    apply_label(arcpy, definition, labels_by_dataset[dataset])
                layer.setDefinition(definition)
            layers.append(layer.name)
        map_code = map_object.spatialReference.factoryCode or map_object.spatialReference.name
        if map_code != (reference.factoryCode or reference.name):
            raise ValueError(f"地图坐标系（{map_object.spatialReference.name}）与图层坐标系"
                             f"（{reference.name}）不一致，出图范围无法定位；{_sr_advice(prepared, '统一坐标系')}。")
        layout = project.createLayout(width, height, "MILLIMETER", name=arguments["title"])
        margin = metrics["margin"]
        title_band = metrics["title_band"]
        side_band = metrics.get("side_band", 0.0)
        bottom_band = metrics.get("bottom_band", 0.0)
        inset = metrics["inset"]
        layout_type = metrics.get("type", "SIDE_COLUMN")

        frame_bottom = margin + bottom_band
        frame_width = width - 2 * margin - side_band
        frame_height = height - 2 * margin - title_band - bottom_band

        frame = layout.createMapFrame(_rect(arcpy, margin, frame_bottom, frame_width, frame_height),
                                      map_object, name="图幅")
        camera = frame.camera
        camera.setExtent(extent)
        frame.camera = camera
        camera = None
        placed = []

        if layout_type == "BOTTOM_PANEL":
            y_base = margin + 2.0
            h_avail = max(16.0, bottom_band - 4.0)
            for name in elements:
                if name == "NORTH_ARROW":
                    geometry = _rect(arcpy, margin + 4.0, y_base + max(0.0, (h_avail - 22.0) / 2.0), 22.0, 22.0)
                elif name in ("SCALE_BAR", "DUAL_SCALE_BAR"):
                    geometry = _rect(arcpy, margin + 30.0, y_base + 2.0, min(56.0, max(36.0, width * 0.22)), max(12.0, h_avail - 4.0))
                elif name == "LEGEND":
                    leg_left = margin + 92.0
                    leg_w = max(40.0, width - margin - leg_left - 6.0)
                    geometry = _rect(arcpy, leg_left, y_base, leg_w, h_avail)
                placed.append(layout.createMapSurroundElement(geometry, SURROUND_TYPES[name], frame,
                                                              name=ELEMENT_LABELS[name]).name)
        elif layout_type == "INSET":
            for name in elements:
                if name == "NORTH_ARROW":
                    geometry = _rect(arcpy, width - margin - 26.0 - inset,
                                     height - margin - title_band - 26.0 - inset, 22.0, 22.0)
                elif name in ("SCALE_BAR", "DUAL_SCALE_BAR"):
                    geometry = _rect(arcpy, margin + inset + 4.0, margin + inset + 4.0, 48.0, 16.0)
                elif name == "LEGEND":
                    leg_h = min(max(36.0, frame_height * 0.45), 70.0)
                    geometry = _rect(arcpy, width - margin - 56.0 - inset, margin + inset + 4.0, 52.0, leg_h)
                placed.append(layout.createMapSurroundElement(geometry, SURROUND_TYPES[name], frame,
                                                              name=ELEMENT_LABELS[name]).name)
        else:
            # SIDE_COLUMN (STANDARD, REPORT, POSTER)
            content_bottom = margin
            content_top = height - margin - title_band
            panel_left = width - side_band + inset if side_band else width - margin - inset - 24.0
            panel_width = max(12.0, side_band - 2.0 * inset) if side_band else 24.0
            for name in elements:
                if name == "LEGEND":
                    geometry = _rect(arcpy, panel_left, content_bottom + 28.0, panel_width,
                                     max(36.0, content_top - content_bottom - 64.0))
                elif name == "NORTH_ARROW":
                    geometry = _rect(arcpy, panel_left, content_top - 30.0, panel_width, 24.0)
                else:
                    geometry = _rect(arcpy, panel_left, content_bottom + 6.0, panel_width, 18.0)
                placed.append(layout.createMapSurroundElement(geometry, SURROUND_TYPES[name], frame,
                                                              name=ELEMENT_LABELS[name]).name)

        _add_title(arcpy, layout, arguments["title"], width, height,
                   width - 2 * margin - side_band, metrics, subtitle=arguments.get("subtitle"))
        project.save()
        result = {"project": str(project_path), "layout": layout.name, "map": map_object.name, "layers": layers,
                  "page_mm": [width, height], "page_size": arguments.get("page_size", "A4"),
                  "orientation": arguments.get("orientation", "LANDSCAPE"), "elements": placed,
                  "layout_style": arguments.get("layout_style", "STANDARD"),
                  "spatial_reference": {"name": reference.name, "wkid": reference.factoryCode},
                  "extent": {"xmin": extent.XMin, "ymin": extent.YMin, "xmax": extent.XMax, "ymax": extent.YMax},
                  "extent_source": "requested" if "extent" in arguments else "data_extent",
                  "symbology": [plan for _, plan in plans],
                  "labels": list(labels_by_dataset.values()),
                  "project_modified": False, "cartography_review": _review_notes(arguments, elements, reference, metrics, width),
                  "next_step": "用 export_layout 传入本 project 路径与 layout 名称导出图片，并在交付前人工检查版面"}
        result["cartography_review"].extend(_requested_extent_notes(arguments, prepared, extent))
        if "subtitle" in arguments:
            result["subtitle"] = arguments["subtitle"]
        return result
    finally:
        del camera, frame, layout, map_object, project


def _build_layout(arcpy, arguments, folder):
    project_path = _target(folder, arguments["output_name"], "aprx")
    template = _blank_template(arcpy)
    prepared = [(dataset, _map_layer(arcpy, dataset)) for dataset in arguments["layers"]]
    extent, reference, _ = _camera_extent(arcpy, arguments, prepared)
    described = dict(prepared)

    def _resolve(entries, what):
        """把 styles/labels 里的 layer 翻成 (路径, 条目, desc)。

        未知图层必须抛 ValueError 而不是 KeyError：validate_call 已挡过一次，但
        _build_layout 也会被直接调用（离线测试与确定性计划执行器），而 KeyError 会被
        上层当成内部错误，用户就看不到「哪个图层写错了」这条可操作信息。
        """
        resolved = []
        for entry in entries:
            target = entry["layer"]
            if target not in described:
                raise ValueError(f"{what} 里的 layer「{target}」不在 layers 中；"
                                 f"本次 layers 是：{', '.join(described)}。")
            resolved.append((target, entry, described[target]))
        return resolved

    # 规划阶段会读源数据（只读），但必须全部排在复制模板之前：
    # 任何拒绝都不该留下半成品 .aprx，也不该创建 cartography 目录。
    plans = [(target, plan_style(arcpy, entry, target, desc))
             for target, entry, desc in _resolve(arguments.get("styles") or [], "styles")]
    label_plans = []
    for target, entry, desc in _resolve(arguments.get("labels") or [], "labels"):
        validate_label_spec(entry, desc)
        label_plans.append((target, dict(entry)))
    elements = arguments.get("elements")
    if elements is None:
        elements = list(DEFAULT_ELEMENTS)
    layout_style, metrics = _layout_metrics(arguments, elements)
    width, height = _page(arguments)
    # Everything that can be refused happens before the template is copied, so a rejected call leaves no stray project.
    staged = _staged(_reserve(project_path), uuid.uuid4().hex)
    result = None
    try:
        shutil.copy2(template, staged)
        result = _fill_layout(arcpy, staged, arguments, prepared, extent, reference, width, height,
                              elements, plans, label_plans, metrics)
        result["layout_style"] = layout_style
        _publish(staged, project_path)
        result["project"] = str(project_path)
    finally:
        staged.unlink(missing_ok=True)
    return result


def _export_layout(arcpy, arguments, folder):
    source = arguments["project"]
    if source.upper() != "CURRENT" and not Path(source).is_file():
        raise ValueError(f"工程文件不存在：{source}；请提供 .aprx 的绝对路径，或使用任务目录中 build_layout 的输出。")
    output = _target(folder, arguments["output_name"], EXPORT_EXTENSIONS[arguments["format"]])
    staged = _staged(output, uuid.uuid4().hex)
    project = arcpy.mp.ArcGISProject(source)
    try:
        layouts = project.listLayouts()
        names = ", ".join(item.name for item in layouts) or "（无布局，请先用 build_layout 创建）"
        wanted = arguments.get("layout")
        if wanted:
            layout = next((item for item in layouts if item.name == wanted), None)
            if layout is None:
                raise ValueError(f"工程中没有名为「{wanted}」的布局；现有布局：{names}。")
        elif len(layouts) == 1:
            layout = layouts[0]
        else:
            raise ValueError(f"工程里有 {len(layouts)} 个布局，必须指定 layout 名称：{names}。")
        _unwrap_text_symbol_references(layout)
        export_format = arcpy.mp.CreateExportFormat(arguments["format"], str(_reserve(staged)))
        export_format.resolution = arguments.get("dpi", 300)
        produced = layout.export(export_format)
        path = Path(produced if isinstance(produced, str) and produced else staged)
        if path.resolve() != staged.resolve():
            raise RuntimeError(f"ArcGIS 未按声明路径生成导出文件（实际写到 {path}）；本次未交付。")
        if not staged.is_file() or staged.stat().st_size == 0:
            raise RuntimeError("ArcGIS 未生成导出文件；请检查布局是否包含图幅与可见图层。")
        _publish(staged, output)
        return {"output": str(output), "bytes": output.stat().st_size, "format": arguments["format"],
                "dpi": export_format.resolution, "layout": layout.name,
                "elements": [element.name for element in layout.listElements()],
                "project": source, "project_modified": False}
    finally:
        del project
        staged.unlink(missing_ok=True)


def _unwrap_text_symbol_references(layout):
    """Normalize projects created by the broken 0.2.0 CIM wrapper before exporting, without saving them."""
    definition = layout.getDefinition("V3")
    changed = False
    for element in definition.elements:
        graphic = getattr(element, "graphic", None)
        if graphic is None or not hasattr(graphic, "text"):
            continue
        reference = getattr(graphic, "symbol", None)
        if type(reference).__name__ != "CIMSymbolReference":
            continue
        symbol = getattr(reference, "symbol", None)
        if type(symbol).__name__ != "CIMTextSymbol":
            continue
        graphic.symbol = symbol
        changed = True
    if changed:
        layout.setDefinition(definition)


def execute_cartography(name, arguments, folder, arcpy):
    if name == "build_layout":
        return _build_layout(arcpy, arguments, folder)
    if name == "export_layout":
        return _export_layout(arcpy, arguments, folder)
    raise ValueError(f"Unimplemented cartography tool: {name}")
