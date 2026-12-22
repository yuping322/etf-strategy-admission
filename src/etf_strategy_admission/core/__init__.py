"""L0 shared core infrastructure: hashing, atomic I/O, parsing, time, metrics, and calendar."""

from .hashing import sha256_bytes, sha256_dataframe, sha256_file
from .io import (
    atomic_write_csv,
    atomic_write_json,
    atomic_write_parquet,
    atomic_write_text,
    ensure_relative_path,
    load_strict_json,
    read_json,
    read_table,
)
from .metrics import TRADING_DAYS_PER_YEAR, annualized_volatility, max_drawdown, sharpe_ratio
from .parsing import (
    normalize_trade_date,
    parse_strict_bool,
    parse_strict_bool_series,
    require_finite_float,
)
from .rebalance_calendar import should_rebalance_on_date
from .time import SHANGHAI_TZ, normalize_shanghai_utc, shanghai_now_iso

__all__ = [
    "SHANGHAI_TZ",
    "TRADING_DAYS_PER_YEAR",
    "annualized_volatility",
    "atomic_write_csv",
    "atomic_write_json",
    "atomic_write_parquet",
    "atomic_write_text",
    "ensure_relative_path",
    "load_strict_json",
    "max_drawdown",
    "normalize_shanghai_utc",
    "normalize_trade_date",
    "parse_strict_bool",
    "parse_strict_bool_series",
    "read_json",
    "read_table",
    "require_finite_float",
    "sha256_bytes",
    "sha256_dataframe",
    "sha256_file",
    "shanghai_now_iso",
    "sharpe_ratio",
    "should_rebalance_on_date",
]
