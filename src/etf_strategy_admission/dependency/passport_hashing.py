"""AST-normalized logic hashing and canonical weights hashing for ETF admission passports."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from ..core.hashing import sha256_file
from ..registry import _resolve_module_file

REQUIRED_WEIGHT_COLUMNS = ("date", "symbol", "target_weight", "cash_target_weight")
CASH_SENTINEL_SYMBOL = "__CASH__"

compute_file_sha256 = sha256_file


def resolve_strategy_module_path(
    bundle_root: Path | None,
    entrypoint: str,
    *,
    card_path: Path | None = None,
    project_root: Path | None = None,
) -> Path | None:
    """Locate the Python source file backing a ``module:callable`` entrypoint."""
    if not entrypoint:
        return None
    module_name = entrypoint.split(":", 1)[0].strip()
    if not module_name:
        return None
    if card_path is not None and bundle_root is not None:
        resolved = _resolve_module_file(
            card_path=card_path,
            strategy_root=bundle_root,
            project_root=project_root or bundle_root.parent,
            module_name=module_name,
        )
        if resolved is not None and resolved.is_file():
            return resolved
    if bundle_root is None:
        return None
    parts = [p for p in module_name.split(".") if p]
    leaf = parts[-1] if parts else ""
    candidates: list[Path] = []
    if parts:
        candidates.extend(
            [
                (bundle_root / Path(*parts)).with_suffix(".py"),
                bundle_root / Path(*parts) / "__init__.py",
                (bundle_root.parent / Path(*parts)).with_suffix(".py"),
                bundle_root.parent / Path(*parts) / "__init__.py",
            ]
        )
    if leaf:
        candidates.extend([bundle_root / f"{leaf}.py", bundle_root.parent / f"{leaf}.py"])
    for candidate in candidates:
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
        raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
        allow_nan=False,
    ).encode("utf-8")


def _is_helper_bundle_py(path: Path, bundle_root: Path) -> bool:
    rel_parts = path.relative_to(bundle_root).parts
    if any(part in {"tests", "fixtures", "__pycache__", ".pytest_cache"} for part in rel_parts):
        return False
    return not path.name.startswith("test_")


def _hash_python_ast(digest: hashlib._Hash, path: Path, label: str) -> None:
    src = path.read_text(encoding="utf-8")
    tree = _strip_docstrings(ast.parse(src, filename=str(path)))
    ast_dump = ast.dump(tree, include_attributes=False)
    digest.update(f"|AST:{label}:".encode())
    digest.update(ast_dump.encode("utf-8"))


def compute_logic_sha256(
    *,
    module_path: Path | None,
    card_path: Path,
    profile_path: Path,
    data_requirements_path: Path | None = None,
    bundle_root: Path | None = None,
) -> str:
    """Compute AST-normalized source hash combined with canonical card/profile YAML hashes.

    Fails closed when ``module_path`` is missing or not a file.
    """
    if module_path is None or not module_path.is_file():
        raise FileNotFoundError(f"strategy module file not found for logic_sha256: {module_path!r}")
    digest = hashlib.sha256()
    digest.update(b"CARD:")
    digest.update(_canonical_yaml_bytes(card_path))
    digest.update(b"|PROFILE:")
    digest.update(_canonical_yaml_bytes(profile_path))
    if data_requirements_path is not None and data_requirements_path.is_file():
        digest.update(b"|DATA_REQ:")
        digest.update(_canonical_yaml_bytes(data_requirements_path))

    py_targets: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    resolved_entry = module_path.resolve()
    if bundle_root is not None and bundle_root.is_dir():
        resolved_root = bundle_root.resolve()
        for py_file in sorted(resolved_root.rglob("*.py")):
            if _is_helper_bundle_py(py_file, resolved_root):
                resolved_py = py_file.resolve()
                if resolved_py not in seen:
                    seen.add(resolved_py)
                    rel = py_file.relative_to(resolved_root).as_posix()
                    py_targets.append((rel, resolved_py))
    if resolved_entry not in seen:
        py_targets.append((resolved_entry.name, resolved_entry))

    py_targets.sort(key=lambda item: item[0])
    for label, target_path in py_targets:
        _hash_python_ast(digest, target_path, label)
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
    parsed_dates = pd.to_datetime(norm["date"], errors="coerce")
    if parsed_dates.isna().any():
        raise ValueError("weights frame contains invalid or NaT date values")
    if isinstance(parsed_dates.dtype, pd.DatetimeTZDtype):
        parsed_dates = parsed_dates.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    norm["date"] = parsed_dates.dt.strftime("%Y-%m-%d")
    norm["symbol"] = norm["symbol"].astype(str)
    norm["target_weight"] = pd.to_numeric(norm["target_weight"], errors="coerce").astype(float)
    cash_num = pd.to_numeric(norm["cash_target_weight"], errors="coerce").astype(float)
    if cash_num.isna().any() or not np.isfinite(cash_num).all():
        raise ValueError("weights frame contains NaN or non-finite cash_target_weight")
    norm["cash_target_weight"] = cash_num
    norm = norm.sort_values(["date", "symbol"], kind="mergesort").reset_index(drop=True)
    return norm


def _canon_zero(value: float) -> float:
    return 0.0 if abs(value) < 1e-12 else value


def compute_weights_sha256(df: pd.DataFrame) -> str:
    """Compute a deterministic SHA-256 hash over canonicalized ETF target weights."""
    if df.empty:
        return hashlib.sha256(b"EMPTY").hexdigest()
    norm = normalize_weights_frame(df)
    digest = hashlib.sha256()
    for row in norm.itertuples(index=False, name=None):
        date_s: Any = row[0]
        sym_s: Any = row[1]
        tw = _canon_zero(float(row[2]))
        cw = _canon_zero(float(row[3]))
        digest.update(f"{date_s}|{sym_s}|{tw:.8f}|{cw:.8f}\n".encode())
    return digest.hexdigest()
