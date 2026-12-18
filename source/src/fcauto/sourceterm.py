# -*- coding: utf-8 -*-
"""Release for each event sequence - builds the source file for the dose module.

'module' : the release file written by the physics module ('release' in collect())
           is passed as is to the dose module.
"""
import os
import shutil

from .util import LOG

SOURCE_MODES = ("module",)


def build_source(seq: dict, mode: str, seq_dir: str, log=LOG) -> str:
    """Source file of one event sequence for the dose module (a copy of the physics module's release file in the event sequence folder)."""
    if mode not in SOURCE_MODES:
        raise ValueError("Unknown release method (source_mode): %s (available: %s)" % (mode, ", ".join(SOURCE_MODES)))
    files = seq.get("files") or {}
    os.makedirs(seq_dir, exist_ok=True)
    src = files.get("release")
    if not src or not os.path.exists(src):
        raise FileNotFoundError("Event sequence %s has no release file (release) from the physics module" % seq["seq_id"])
    out = os.path.join(seq_dir, "source_module" + os.path.splitext(src)[1])
    shutil.copy2(src, out)
    return out
