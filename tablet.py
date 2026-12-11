"""Compatibility launcher: same as `python -m behanc`."""
import os
from pathlib import Path
import sys

if __name__ == '__main__':
    os.chdir(Path(__file__).resolve().parent)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from behanc.__main__ import main
    raise SystemExit(main())
