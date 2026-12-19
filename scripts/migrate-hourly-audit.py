#!/usr/bin/env python3
"""Compatibility entrypoint for the canonical Master hourly audit migration."""
import importlib.util
from pathlib import Path

_path = Path(__file__).resolve().parents[1] / "deploy/master/scripts/irangate-pg-hourly-audit.py"
_spec = importlib.util.spec_from_file_location("surena_hourly_audit", _path)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
migrate = _module.migrate
LEGACY_BODY = _module.LEGACY_BODY
HOURLY_BODY = _module.HOURLY_BODY
main = _module.main

if __name__ == "__main__":
    main()
