from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
SRC = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
for bundle_root in sorted((ROOT / "strategies").glob("*/")):
    if (bundle_root / "pyproject.toml").exists() and str(bundle_root) not in sys.path:
        sys.path.insert(0, str(bundle_root))
