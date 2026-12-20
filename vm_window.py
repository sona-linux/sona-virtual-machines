#!/usr/bin/env python3
"""Run Sona Virtual Machines from this folder: python3 vm_window.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sonavm.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
