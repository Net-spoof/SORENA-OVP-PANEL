#!/usr/bin/env python3
"""Compatibility entry point: presence and usage share one serialized writer."""
import os
from pathlib import Path

tool = Path("/usr/local/bin/irangate-pg-usage-tick.py")
if not tool.is_file():
    raise SystemExit("Authoritative usage tick is not installed")
os.execv(str(tool), [str(tool), "--apply"])
