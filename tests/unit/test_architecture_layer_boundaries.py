"""AST-based architectural layer boundary & transitive-isolation checks (L0-L3 modular monolith)."""

from __future__ import annotations

import ast
from collections import deque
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
    "integrations",
    "registry_capabilities",
    "config",
    "models",
    "artifacts",
    "primitives",
    "cards",
    "profiles",
    "runtime_spec",
    "strategy_api",
    "registry",
    "taxonomy",
    "lifecycle",
    "portfolio/aggregator",
    "portfolio/enhancements",
    "portfolio/fpe_bridge",
)
L1_PACKAGES: tuple[str, ...] = (
    "admission",
    "governance",
    "rules",
    "decision",
    "review",
    "ai_judge",
    "evaluation",
    "lockbox",
    "runner_support",
    "trial_artifacts",
)
L1_FACADES: tuple[str, ...] = (
    "runner",
    "periodic",
    "automated_governance",
)
L2_PACKAGES: tuple[str, ...] = (
    "research",
    "portfolio/backtest",
)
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
        for pkg in (*L1_PACKAGES, *L1_FACADES)
    ),
    *(
        (pkg, (*L3_PACKAGES, *L3_FACADES, "cli"))
        for pkg in L2_PACKAGES
    ),
    *(
        (pkg, (*L1_PACKAGES, *L1_FACADES, *L2_PACKAGES, "cli"))
        for pkg in (*L3_PACKAGES, "forward", "paper", "paper_book", "daily_report")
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


def _extract_imports(
    package_root: Path, file_path: Path, *, top_level_only: bool = False
) -> list[tuple[int, str]]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    nodes = list(tree.body) if top_level_only else list(ast.walk(tree))
    found: list[tuple[int, str]] = []
    for node in nodes:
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
    dotted = forbidden_subpkg.replace("/", ".")
    prefix = f"{BASE_PKG}.{dotted}"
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


def _module_name_for_file(package_root: Path, file_path: Path) -> str:
    rel = file_path.relative_to(package_root)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    return ".".join([BASE_PKG, *parts]) if parts else BASE_PKG


def _build_eager_module_graph(package_root: Path) -> dict[str, set[str]]:
    """Build the eager (top-level import) dependency graph across all package modules."""
    all_files = sorted(p for p in package_root.rglob("*.py") if "__pycache__" not in p.parts)
    known = {_module_name_for_file(package_root, p) for p in all_files}
    graph: dict[str, set[str]] = {m: set() for m in known}
    for py_file in all_files:
        src = _module_name_for_file(package_root, py_file)
        for _, target in _extract_imports(package_root, py_file, top_level_only=True):
            # Resolve to nearest known module/package
            cand = target
            while cand and cand != BASE_PKG:
                if cand in known:
                    if cand != src:
                        graph[src].add(cand)
                    break
                if "." not in cand:
                    break
                cand = cand.rsplit(".", 1)[0]
    return graph


def _reachable(graph: dict[str, set[str]], starts: list[str]) -> set[str]:
    seen: set[str] = set()
    queue: deque[str] = deque(starts)
    while queue:
        cur = queue.popleft()
        if cur in seen:
            continue
        seen.add(cur)
        for nxt in graph.get(cur, ()):
            if nxt not in seen:
                queue.append(nxt)
    return seen


def test_architecture_layer_boundaries_hold_for_existing_packages() -> None:
    # Ensure the contracts actually cover real packages on disk (non-vacuous).
    checked_files = sum(
        len(_iter_python_files(PACKAGE_ROOT, src)) for src, _ in LAYER_CONTRACTS
    )
    assert checked_files >= 120, f"expected >= 120 files checked, got {checked_files}"
    violations = find_layer_violations(PACKAGE_ROOT)
    assert not violations, "Layer boundary violations:\n" + "\n".join(violations)


def test_transitive_layer_isolation_holds() -> None:
    """Verify eager imports never transitively leak across L0/L1/L2/L3 boundaries."""
    graph = _build_eager_module_graph(PACKAGE_ROOT)

    l3_starts = [
        m for m in graph if m == f"{BASE_PKG}.runtime" or m.startswith(f"{BASE_PKG}.runtime.")
    ]
    l3_reached = _reachable(graph, l3_starts)
    l3_forbidden = (*L1_PACKAGES, *L1_FACADES, *L2_PACKAGES, "cli")
    l3_leaks = sorted(
        m for m in l3_reached if any(_matches_forbidden(m, f) for f in l3_forbidden)
    )
    assert not l3_leaks, f"L3 runtime transitively imports forbidden modules: {l3_leaks}"

    l1_starts = [
        m
        for m in graph
        if any(m == f"{BASE_PKG}.{p}" or m.startswith(f"{BASE_PKG}.{p}.") for p in L1_PACKAGES)
    ]
    l1_reached = _reachable(graph, l1_starts)
    l1_forbidden = (*L2_PACKAGES, *L3_PACKAGES, *L3_FACADES, "cli")
    l1_leaks = sorted(
        m for m in l1_reached if any(_matches_forbidden(m, f) for f in l1_forbidden)
    )
    assert not l1_leaks, f"L1 packages transitively import forbidden modules: {l1_leaks}"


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


def test_no_unqualified_pct_change_in_src() -> None:
    """AST guard: forbid .pct_change() without explicit fill_method in src/ and strategies/."""
    repo_root = PACKAGE_ROOT.parents[1]
    scan_dirs = [
        PACKAGE_ROOT,
        repo_root / "strategies_candidates",
        repo_root / "tools",
        repo_root / "scripts",
    ]
    violations: list[str] = []
    for base in scan_dirs:
        if not base.is_dir():
            continue
        for py_file in sorted(p for p in base.rglob("*.py") if "__pycache__" not in p.parts):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "pct_change"
                ):
                    has_fill_method = any(kw.arg == "fill_method" for kw in node.keywords)
                    if not has_fill_method:
                        rel = py_file.relative_to(repo_root).as_posix()
                        violations.append(
                            f"{rel}:{node.lineno}: pct_change() missing fill_method=None"
                        )
    assert not violations, "Unqualified pct_change() calls found:\n" + "\n".join(violations)


def test_no_raw_to_datetime_normalize_in_redteam() -> None:
    """AST/source guard: redteam must use normalize_shanghai_dates, never raw dt.normalize."""
    redteam_dir = PACKAGE_ROOT / "admission" / "redteam"
    violations: list[str] = []
    for py_file in sorted(p for p in redteam_dir.rglob("*.py") if "__pycache__" not in p.parts):
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), 1):
            if "to_datetime(" in line and ".dt.normalize()" in line:
                rel = py_file.relative_to(PACKAGE_ROOT).as_posix()
                violations.append(f"{rel}:{lineno}: use normalize_shanghai_dates instead")
    assert not violations, "Raw to_datetime().dt.normalize() in redteam:\n" + "\n".join(violations)


def test_framework_ast_invariants_across_src_tools_scripts() -> None:
    """Permanent AST guard: zero mutable defaults, bare except, unseeded RNG, or unsafe exec."""
    repo_root = PACKAGE_ROOT.parents[1]
    scan_dirs = [PACKAGE_ROOT, repo_root / "tools", repo_root / "scripts"]
    violations: list[str] = []

    for base in scan_dirs:
        if not base.is_dir():
            continue
        for py_file in sorted(p for p in base.rglob("*.py") if "__pycache__" not in p.parts):
            rel = py_file.relative_to(repo_root).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    defaults = [
                        *node.args.defaults,
                        *(d for d in node.args.kw_defaults if d is not None),
                    ]
                    for d in defaults:
                        if isinstance(d, (ast.List, ast.Dict, ast.Set)):
                            violations.append(
                                f"{rel}:{node.lineno}: mutable default arg in {node.name}()"
                            )
                elif isinstance(node, ast.ExceptHandler) and node.type is None:
                    violations.append(f"{rel}:{node.lineno}: bare except:")
                elif isinstance(node, ast.Assert) and base == PACKAGE_ROOT:
                    violations.append(f"{rel}:{node.lineno}: runtime assert in src/")
                elif isinstance(node, ast.Call):
                    if (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "default_rng"
                        and not node.args
                        and not node.keywords
                    ):
                        violations.append(f"{rel}:{node.lineno}: unseeded default_rng()")
                    fn = ast.unparse(node.func)
                    if fn in ("eval", "exec", "pickle.loads", "pickle.load"):
                        violations.append(f"{rel}:{node.lineno}: forbidden {fn}()")
                    if fn == "yaml.load" and not any(kw.arg == "Loader" for kw in node.keywords):
                        violations.append(f"{rel}:{node.lineno}: unsafe yaml.load() without Loader")
                    if any(
                        kw.arg == "shell"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                        for kw in node.keywords
                    ):
                        violations.append(f"{rel}:{node.lineno}: forbidden shell=True")

    assert not violations, "Framework AST invariant violations:\n" + "\n".join(violations)
