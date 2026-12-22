"""Allow running the CLI package via ``python -m etf_strategy_admission.cli``."""

from __future__ import annotations

from . import main

if __name__ == "__main__":
    raise SystemExit(main())
