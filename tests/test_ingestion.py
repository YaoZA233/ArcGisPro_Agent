import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from arcgis_agent.catalog import approval_details, validate_call
from arcgis_agent.hints import hint_for
from arcgis_agent.gis_tools import _import_table_points, _point_columns, _point_xy


class IngestionContractTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_import_table_points_schema(self):
        validate_call("import_table_points", {"dataset": "C:/data/stations.csv", "output_name": "stations"})
        validate_call("import_table_points", {"dataset": "C:/data/stations.xlsx\\Sheet1$", "output_name": "stations",
                                              "lat_field": "lat", "lon_field": "lon", "wkid": 4490})
        bad = [{"dataset": "C:/data/stations.txt", "output_name": "stations"},
               {"dataset": "C:/data/stations.csv"},
               {"dataset": "C:/data/stations.csv", "output_name": "stations", "wkid": 0},
               {"dataset": "C:/data/stations.csv", "output_name": "stations", "lat_field": ""}]
        for arguments in bad:
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                validate_call("import_table_points", arguments)

    def test_convert_dataset_schema(self):
        validate_call("convert_dataset", {"dataset": "C:/data/area.gpkg\\layer", "output_name": "area"})
        validate_call("convert_dataset", {"dataset": "C:/data/placemarks.kml", "output_name": "places"})
        with self.assertRaises(ValueError):
            validate_call("convert_dataset", {"dataset": "C:/data/area.gpkg\\layer"})

    def test_approval_previews_declare_outputs(self):
        table = approval_details("import_table_points", {"dataset": "C:/d/s.csv", "output_name": "stations"}, self.root)
        self.assertTrue(table["writes"])
        self.assertEqual(table["expected_outputs"], [str(self.root.resolve() / "results.gdb" / "stations")])
        kml = approval_details("convert_dataset", {"dataset": "C:/d/p.kml", "output_name": "places"}, self.root)
        self.assertEqual(kml["expected_outputs"], [str(self.root.resolve() / "kml_places" / "places.gdb")])
        gpkg = approval_details("convert_dataset", {"dataset": "C:/d/a.gpkg\\l", "output_name": "area"}, self.root)
        self.assertEqual(gpkg["expected_outputs"], [str(self.root.resolve() / "results.gdb" / "area")])

    def test_hints_for_common_failures(self):
        self.assertIn("地理数据库", hint_for("UnicodeDecodeError: 'utf-8' codec can't decode byte 0x90"))
        self.assertIsNotNone(hint_for("ERROR 000732: Dataset does not exist"))
        self.assertIsNotNone(hint_for("ERROR 000800: The value is not a member of the list"))
        self.assertIsNotNone(hint_for("A geographic transformation is required"))
        self.assertIsNone(hint_for("everything completed normally"))


class PointImportBehaviorTests(unittest.TestCase):
    def test_ambiguous_columns_require_known_wkid(self):
        for columns in (("x", "y"), ("X_COORD", "latitude")):
            with self.subTest(columns=columns), self.assertRaisesRegex(ValueError, "显式提供 wkid"):
                _point_columns(list(columns), {})
        self.assertEqual(_point_columns(["x", "y"], {"wkid": 3857}), ("y", "x"))
        self.assertEqual(_point_columns(["longitude", "latitude"], {}), ("latitude", "longitude"))
        with self.assertRaisesRegex(ValueError, "不同的坐标列"):
            _point_columns(["coord"], {"lat_field": "coord", "lon_field": "coord", "wkid": 4326})

    def test_wgs84_bounds_and_nonfinite_values(self):
        self.assertEqual(_point_xy(180, -90, 4326), (180, -90))
        for x, y in ((181, 0), (0, 91), (float("inf"), 0), (None, 1), ("bad", 2)):
            with self.subTest(x=x, y=y):
                self.assertIsNone(_point_xy(x, y, 4326))
        self.assertEqual(_point_xy(300000, 3200000, 3857), (300000, 3200000))

    def test_import_counts_invalid_wgs84_rows_and_reports_assumption(self):
        rows = [("110", "30"), ("181", "30"), ("110", "91"), ("bad", "30")]
        inserted = []
        class Cursor:
            def __init__(self, source=None):
                self.source = source
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def __iter__(self):
                return iter(self.source)
            def insertRow(self, row):
                inserted.append(row)
        arcpy = SimpleNamespace(
            SpatialReference=lambda wkid: SimpleNamespace(factoryCode=wkid),
            management=SimpleNamespace(CreateFeatureclass=lambda *a, **kw: None, AddField=lambda *a, **kw: None),
            da=SimpleNamespace(SearchCursor=lambda *a: Cursor(rows), InsertCursor=lambda *a: Cursor()),
            GetMessages=lambda: "",
        )
        fields = [SimpleNamespace(name=name, type="String", length=20) for name in ("longitude", "latitude")]
        with patch("arcgis_agent.gis_tools._output", return_value="C:/scratch/results.gdb/points"):
            result = _import_table_points(arcpy, {"output_name": "points"}, Path("."),
                                          SimpleNamespace(fields=fields), "input.csv")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["skipped_rows"], 3)
        self.assertTrue(result["wkid_assumed"])
        self.assertEqual(inserted[0][-1], (110.0, 30.0))
        self.assertIn("不代表坐标正确", result["coordinate_review"])

class WorkerHintTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def runtime(self):
        from arcgis_agent.runtime import ArcPyRuntime
        return ArcPyRuntime(Path(sys.executable))

    def test_worker_failure_carries_hint(self):
        failure = subprocess.CompletedProcess(["worker"], 1, "", "ERROR 000732: Dataset does not exist")
        with patch("arcgis_agent.runtime.subprocess.run", return_value=failure):
            result = self.runtime().call("describe", {"dataset": "C:/d/missing.shp"}, self.root)
        self.assertEqual(result["error"]["type"], "WorkerFailure")
        self.assertIn("hint", result["error"])

    def test_timeout_carries_hint(self):
        expired = subprocess.TimeoutExpired(["worker"], 180)
        with patch("arcgis_agent.runtime.subprocess.run", side_effect=expired):
            result = self.runtime().call("describe", {"dataset": "C:/d/x.shp"}, self.root)
        self.assertEqual(result["error"]["type"], "Timeout")
        self.assertIn("hint", result["error"])


if __name__ == "__main__":
    unittest.main()
