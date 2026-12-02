"""Publish complete files without overwriting an existing destination."""
from __future__ import annotations

import os


def publish_new_file(staged, target):
    """Publish a sibling file exclusively; caller owns cleanup of the staging name.

    Windows rename refuses an existing destination. POSIX rename can overwrite,
    so on POSIX an exclusive hard link is used instead.
    """
    try:
        if os.name == "nt":
            os.rename(staged, target)
        else:
            os.link(staged, target)
    except FileExistsError as exc:
        raise ValueError(f"输出已存在，禁止覆盖：{target}") from exc
