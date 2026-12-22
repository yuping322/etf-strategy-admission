"""AST-based architectural layer boundary checks (L0-L3 modular monolith)."""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "etf_strategy_admission"
BASE_PKG = "etf_strategy_admission"

L0_PACKAGES: tuple[str, ...] = (
    "core",
    "data",
    "intent",
    "execution",
    "accounting",
    "dependency",
    "registry_capabilities",
)
L1_PACKAGES: tuple[str, ...] = (
    "admission",
    "governance",
    "rules",
)
L1_FACADES: tuple[str, ...] = (
    "decision",
    "runner",
    "periodic",
    "automated_governance",
)
L2_PACKAGES: tuple[str, ...] = ("research",)
L3_PACKAGES: tuple[str, ...] = ("runtime",)
L3_FACADES: tuple[str, ...] = (
    "daily_paper",
    "forward",
    "paper",
    "paper_book",
    "daily_report",
)

# (source_subpackage_or_module, forbidden_target_subpackages_or_modules)
LAYER_CONTRACTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    *(
        (pkg, (*L1_PACKAGES, *L1_FACADES, *L2_PACKAGES, *L3_PACKAGES, *L3_FACADES, "cli"))
        for pkg in L0_PACKAGES
    ),
    *(
        (pkg, (*L2_PACKAGES, *L3_PACKAGES, *L3_FACADES, "cli"))
        for pkg in L1_PACKAGES
    ),
    *(
        (pkg, (*L3_PACKAGES, *L3_FACADES, "cli"))
        for pkg in L2_PACKAGES
    ),
    *(
        (pkg, (*L1_PACKAGES, *L1_FACADES, *L2_PACKAGES, "cli"))
        for pkg in L3_PACKAGES
    ),
)


def _iter_python_files(package_root: Path, subpkg: str) -> list[Path]:
    subpkg_dir = package_root / subpkg
    if subpkg_dir.is_dir():
        return sorted(p for p in subpkg_dir.rglob("*.py") if "__pycache__" not in p.parts)
    module_file = package_root / f"{subpkg}.py"
    if module_file.is_file():
        return [module_file]
    return []


def _resolve_relative_module(
    package_root: Path, file_path: Path, level: int, module: str | None
) -> str:
    rel_parts = list(file_path.relative_to(package_root).parts)
    pkg_parts = [BASE_PKG, *rel_parts[:-1]]
    if level > 1:
        trim = level - 1
        pkg_parts = pkg_parts[:-trim] if trim < len(pkg_parts) else [BASE_PKG]
    if module:
        return ".".join([*pkg_parts, module])
    return ".".join(pkg_parts)


def _extract_imports(package_root: Path, file_path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                target = _resolve_relative_module(package_root, file_path, node.level, node.module)
                found.append((node.lineno, target))
                if target == BASE_PKG:
                    for alias in node.names:
                        if alias.name != "*":
                            found.append((node.lineno, f"{BASE_PKG}.{alias.name}"))
            elif node.module:
                found.append((node.lineno, node.module))
                if node.module == BASE_PKG:
                    for alias in node.names:
                        if alias.name != "*":
                            found.append((node.lineno, f"{BASE_PKG}.{alias.name}"))
    return found


def _matches_forbidden(imported_module: str, forbidden_subpkg: str) -> bool:
    prefix = f"{BASE_PKG}.{forbidden_subpkg}"
    return imported_module == prefix or imported_module.startswith(f"{prefix}.")


def find_layer_violations(
    package_root: Path,
    contracts: tuple[tuple[str, tuple[str, ...]], ...] = LAYER_CONTRACTS,
) -> list[str]:
    violations: list[str] = []
    for source_subpkg, forbidden_targets in contracts:
        for py_file in _iter_python_files(package_root, source_subpkg):
            rel_path = py_file.relative_to(package_root).as_posix()
            for lineno, imported in _extract_imports(package_root, py_file):
                for forbidden in forbidden_targets:
                    if _matches_forbidden(imported, forbidden):
                        violations.append(
                            f"{rel_path}:{lineno}: {source_subpkg} must not import {imported}"
                        )
    return violations


def test_architecture_layer_boundaries_hold_for_existing_packages() -> None:
    # Ensure the contracts actually cover real packages on disk (non-vacuous).
    checked_files = sum(
        len(_iter_python_files(PACKAGE_ROOT, src)) for src, _ in LAYER_CONTRACTS
    )
    assert checked_files >= 30, f"expected >= 30 files checked, got {checked_files}"
    violations = find_layer_violations(PACKAGE_ROOT)
    assert not violations, "Layer boundary violations:\n" + "\n".join(violations)


def test_architecture_layer_boundary_verifier_detects_violations(tmp_path: Path) -> None:
    pkg = tmp_path / BASE_PKG
    for name in ("core", "admission", "research", "runtime"):
        (pkg / name).mkdir(parents=True)

    (pkg / "core" / "bad.py").write_text(
        "import etf_strategy_admission.research.backtest\n"
        "from etf_strategy_admission import cli\n",
        encoding="utf-8",
    )
    (pkg / "runtime" / "bad.py").write_text(
        "from .. import admission\n"
        "from etf_strategy_admission.research.backtest import run_portfolio_backtest\n",
        encoding="utf-8",
    )
    (pkg / "admission" / "bad.py").write_text(
        "from ..paper import _hash_frame\n",
        encoding="utf-8",
    )
    (pkg / "research" / "bad.py").write_text(
        "from etf_strategy_admission.runtime.paper.scheduler import run_daily_paper\n",
        encoding="utf-8",
    )

    violations = find_layer_violations(pkg)
    assert any("core/bad.py:1:" in v and "research.backtest" in v for v in violations)
    assert any("core/bad.py:2:" in v and "cli" in v for v in violations)
    assert any("runtime/bad.py:1:" in v and "admission" in v for v in violations)
    assert any("runtime/bad.py:2:" in v and "research.backtest" in v for v in violations)
    assert any("admission/bad.py:1:" in v and "paper" in v for v in violations)
    assert any("research/bad.py:1:" in v and "runtime.paper.scheduler" in v for v in violations)
