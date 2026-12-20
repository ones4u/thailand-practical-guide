#!/usr/bin/env python3
"""Build this site into docs/ (served by GitHub Pages from main /docs).

    python3 build.py
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

if __name__ == "__main__":
    sys.exit(
        subprocess.run(
            [sys.executable, str(ROOT / "_shared" / "build.py"), str(ROOT)],
            check=False,
        ).returncode
    )
