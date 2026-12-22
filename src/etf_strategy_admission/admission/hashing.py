"""AST-normalized logic hashing and canonical weights hashing for ETF admission passports."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

REQUIRED_WEIGHT_COLUMNS = ("date", "symbol", "target_weight", "cash_target_weight")


def compute_file_sha256(path: Path) -> str:
    """Compute raw SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_strategy_module_path(bundle_root: Path | None, entrypoint: str) -> Path | None:
    """Locate the Python source file backing a ``module:callable`` entrypoint."""
    if bundle_root is None or not entrypoint:
        return None
    module_name = entrypoint.split(":", 1)[0].rsplit(".", 1)[-1].strip()
    if not module_name:
        return None
    for candidate in (bundle_root / f"{module_name}.py", bundle_root.parent / f"{module_name}.py"):
        if candidate.is_file():
            return candidate
    return None


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    """Strip docstrings so comment/docstring edits do not invalidate logic_sha256."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                node.body = node.body[1:]
    return tree


def _canonical_yaml_bytes(path: Path) -> bytes:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return json.dumps(
        raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode("utf-8")


def compute_logic_sha256(
    *,
    module_path: Path | None,
    card_path: Path,
    profile_path: Path,
    data_requirements_path: Path | None = None,
) -> str:
    """Compute AST-normalized source hash combined with canonical card/profile YAML hashes."""
    digest = hashlib.sha256()
    digest.update(b"CARD:")
    digest.update(_canonical_yaml_bytes(card_path))
    digest.update(b"|PROFILE:")
    digest.update(_canonical_yaml_bytes(profile_path))
    if data_requirements_path is not None and data_requirements_path.is_file():
        digest.update(b"|DATA_REQ:")
        digest.update(_canonical_yaml_bytes(data_requirements_path))
    if module_path is not None and module_path.is_file():
        src = module_path.read_text(encoding="utf-8")
        tree = _strip_docstrings(ast.parse(src))
        ast_dump = ast.dump(tree, include_attributes=False)
        digest.update(b"|AST:")
        digest.update(ast_dump.encode("utf-8"))
    return digest.hexdigest()


def normalize_weights_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize an ETF weights frame to canonical (date, symbol, target_weight, cash) columns."""
    if df.empty:
        return pd.DataFrame(columns=list(REQUIRED_WEIGHT_COLUMNS))
    out = df.copy()
    if "date" not in out.columns:
        for alias in ("as_of_date", "trade_date", "signal_date"):
            if alias in out.columns:
                out["date"] = out[alias]
                break
    if "symbol" not in out.columns:
        for alias in ("security_code", "ts_code", "ticker"):
            if alias in out.columns:
                out["symbol"] = out[alias]
                break
    if "target_weight" not in out.columns:
        for alias in ("weight",):
            if alias in out.columns:
                out["target_weight"] = out[alias]
                break
    if "cash_target_weight" not in out.columns:
        out["cash_target_weight"] = 0.0
    missing = [col for col in REQUIRED_WEIGHT_COLUMNS if col not in out.columns]
    if missing:
        raise ValueError(f"weights frame missing required columns: {missing}")
    norm = out.loc[:, list(REQUIRED_WEIGHT_COLUMNS)].copy()
    norm["date"] = pd.to_datetime(norm["date"]).dt.strftime("%Y-%m-%d")
    norm["symbol"] = norm["symbol"].astype(str)
    norm["target_weight"] = pd.to_numeric(norm["target_weight"], errors="coerce").astype(float)
    norm["cash_target_weight"] = pd.to_numeric(
        norm["cash_target_weight"], errors="coerce"
    ).fillna(0.0).astype(float)
    norm = norm.sort_values(["date", "symbol"], kind="mergesort").reset_index(drop=True)
    return norm


def compute_weights_sha256(df: pd.DataFrame) -> str:
    """Compute a deterministic SHA-256 hash over canonicalized ETF target weights."""
    if df.empty:
        return hashlib.sha256(b"EMPTY").hexdigest()
    norm = normalize_weights_frame(df)
    digest = hashlib.sha256()
    for row in norm.itertuples(index=False, name=None):
        date_s: Any = row[0]
        sym_s: Any = row[1]
        tw: float = float(row[2])
        cw: float = float(row[3])
        digest.update(f"{date_s}|{sym_s}|{tw:.8f}|{cw:.8f}\n".encode())
    return digest.hexdigest()
