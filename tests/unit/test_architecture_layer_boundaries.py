"""AST-based architectural layer boundary & transitive-isolation checks (L0-L3 modular monolith)."""

from __future__ import annotations

import ast
import re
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
    *((pkg, (*L3_PACKAGES, *L3_FACADES, "cli")) for pkg in L2_PACKAGES),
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
    checked_files = sum(len(_iter_python_files(PACKAGE_ROOT, src)) for src, _ in LAYER_CONTRACTS)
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
    l3_leaks = sorted(m for m in l3_reached if any(_matches_forbidden(m, f) for f in l3_forbidden))
    assert not l3_leaks, f"L3 runtime transitively imports forbidden modules: {l3_leaks}"

    l1_starts = [
        m
        for m in graph
        if any(m == f"{BASE_PKG}.{p}" or m.startswith(f"{BASE_PKG}.{p}.") for p in L1_PACKAGES)
    ]
    l1_reached = _reachable(graph, l1_starts)
    l1_forbidden = (*L2_PACKAGES, *L3_PACKAGES, *L3_FACADES, "cli")
    l1_leaks = sorted(m for m in l1_reached if any(_matches_forbidden(m, f) for f in l1_forbidden))
    assert not l1_leaks, f"L1 packages transitively import forbidden modules: {l1_leaks}"

    l0_starts = [
        m
        for m in graph
        if any(
            m == f"{BASE_PKG}.{p.replace('/', '.')}"
            or m.startswith(f"{BASE_PKG}.{p.replace('/', '.')}.")
            for p in L0_PACKAGES
        )
    ]
    l0_reached = _reachable(graph, l0_starts)
    l0_forbidden = (*L1_PACKAGES, *L1_FACADES, *L2_PACKAGES, *L3_PACKAGES, *L3_FACADES, "cli")
    l0_leaks = sorted(m for m in l0_reached if any(_matches_forbidden(m, f) for f in l0_forbidden))
    assert not l0_leaks, f"L0 packages transitively import forbidden modules: {l0_leaks}"

    l2_starts = [
        m
        for m in graph
        if any(
            m == f"{BASE_PKG}.{p.replace('/', '.')}"
            or m.startswith(f"{BASE_PKG}.{p.replace('/', '.')}.")
            for p in L2_PACKAGES
        )
    ]
    l2_reached = _reachable(graph, l2_starts)
    l2_forbidden = (*L3_PACKAGES, *L3_FACADES, "cli")
    l2_leaks = sorted(m for m in l2_reached if any(_matches_forbidden(m, f) for f in l2_forbidden))
    assert not l2_leaks, f"L2 packages transitively import forbidden modules: {l2_leaks}"

    # Verify zero eager module cycles across the entire package
    state: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            st = state.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                cycles.append(" -> ".join([*stack[idx:], nxt]))
            elif st == 0:
                _dfs(nxt)
        stack.pop()
        state[node] = 2

    for mod in sorted(graph):
        if state.get(mod, 0) == 0:
            _dfs(mod)
    assert not cycles, "Eager module import cycles detected:\n" + "\n".join(cycles)


def test_architecture_layer_boundary_verifier_detects_violations(tmp_path: Path) -> None:
    pkg = tmp_path / BASE_PKG
    for name in ("core", "admission", "research", "runtime"):
        (pkg / name).mkdir(parents=True)

    (pkg / "core" / "bad.py").write_text(
        "import etf_strategy_admission.research.backtest\nfrom etf_strategy_admission import cli\n",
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


def test_no_raw_json_loads_in_production_modules() -> None:
    """Prevent silent NaN/Infinity JSON ingestion across src/, tools/, and scripts/."""
    repo_root = Path(__file__).resolve().parents[2]
    scan_roots = (PACKAGE_ROOT, repo_root / "tools", repo_root / "scripts")
    violations: list[str] = []
    for root in scan_roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(repo_root).as_posix()
            if rel == "src/etf_strategy_admission/core/io.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"loads", "load"}
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "json"
                ):
                    kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                    if "parse_constant" not in kw_names:
                        violations.append(f"{rel}:{node.lineno}")
    assert violations == [], (
        "Production/tooling modules must use core.io.load_strict_json or pass parse_constant= "
        "to reject non-standard NaN/Infinity tokens:\n" + "\n".join(violations)
    )


def test_csv_readers_preserve_leading_zero_security_codes(tmp_path: Path) -> None:
    """Canonical CSV readers must preserve A-share leading-zero codes like 000300."""
    from etf_strategy_admission.cli.common import read_frame
    from etf_strategy_admission.core.io import read_table
    from etf_strategy_admission.data.bundle import _read_table as bundle_read_table
    from etf_strategy_admission.data.parquet_provider import _read_table as provider_read_table

    csv_path = tmp_path / "prices.csv"
    csv_path.write_text(
        "security_code,symbol,benchmark_code,index_code,close\n"
        "000300,000905,000852,000001,3800.5\n"
        "510300,159915,000300,000300,3.85\n",
        encoding="utf-8",
    )
    for reader in (read_table, bundle_read_table, provider_read_table, read_frame):
        frame = reader(csv_path)
        assert frame["security_code"].tolist() == ["000300", "510300"]
        assert frame["symbol"].tolist() == ["000905", "159915"]
        assert frame["benchmark_code"].tolist() == ["000852", "000300"]
        assert frame["index_code"].tolist() == ["000001", "000300"]


def test_no_deprecated_pct_change_default_fill_method() -> None:
    """Forbid bare .pct_change() without fill_method=None across repo Python trees."""
    repo_root = Path(__file__).resolve().parents[2]
    scan_roots = (
        PACKAGE_ROOT,
        repo_root / "tools",
        repo_root / "scripts",
    )
    violations: list[str] = []
    for root in scan_roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(repo_root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "pct_change"
                ):
                    kw_map = {kw.arg: ast.unparse(kw.value) for kw in node.keywords if kw.arg}
                    if kw_map.get("fill_method") != "None":
                        violations.append(f"{rel}:{node.lineno}")
    assert violations == [], (
        "All .pct_change() calls must pass fill_method=None to prevent silent NaN forward-fill "
        "and pandas 2.x/3.x deprecation breakage:\n" + "\n".join(violations)
    )


def test_no_raw_to_datetime_normalize_in_src() -> None:
    """AST guard: forbid raw to_datetime().dt.normalize() in src/ (use normalize_trade_date)."""
    repo_root = Path(__file__).resolve().parents[2]
    allowed = {
        "src/etf_strategy_admission/core/parsing.py",
        "src/etf_strategy_admission/admission/redteam/metrics.py",
    }
    violations: list[str] = []
    for py_file in sorted(p for p in PACKAGE_ROOT.rglob("*.py") if "__pycache__" not in p.parts):
        rel = py_file.relative_to(repo_root).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "normalize"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "dt"
                and "to_datetime" in ast.unparse(node.func.value.value)
            ):
                violations.append(f"{rel}:{node.lineno}: use core.parsing.normalize_trade_date")
    assert not violations, "Raw pd.to_datetime(...).dt.normalize() in src/:\n" + "\n".join(
        violations
    )


def test_no_raw_timestamp_or_dti_normalize_in_src() -> None:
    """AST guard: forbid raw Timestamp/DatetimeIndex .normalize() in src/."""
    repo_root = Path(__file__).resolve().parents[2]
    allowed = {
        "src/etf_strategy_admission/core/parsing.py",
    }
    violations: list[str] = []
    for py_file in sorted(p for p in PACKAGE_ROOT.rglob("*.py") if "__pycache__" not in p.parts):
        rel = py_file.relative_to(repo_root).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "normalize"
                and isinstance(node.func.value, ast.Call)
            ):
                inner = ast.unparse(node.func.value.func)
                if inner in ("pd.Timestamp", "Timestamp", "pd.DatetimeIndex", "DatetimeIndex"):
                    violations.append(
                        f"{rel}:{node.lineno}: use core.parsing.normalize_trade_date"
                    )
    assert not violations, (
        "Raw pd.Timestamp(...).normalize() or pd.DatetimeIndex(...).normalize() in src/:\n"
        + "\n".join(violations)
    )


def test_no_raw_to_datetime_on_date_columns_in_src() -> None:
    """AST guard: forbid raw pd.to_datetime on trade/ex/listing/delisting date cols across src/."""
    repo_root = Path(__file__).resolve().parents[2]
    allowed = {"src/etf_strategy_admission/core/parsing.py"}
    date_cols = ("trade_date", "ex_date", "listing_date", "delisting_date")
    violations: list[str] = []
    for py_file in sorted(p for p in PACKAGE_ROOT.rglob("*.py") if "__pycache__" not in p.parts):
        rel = py_file.relative_to(repo_root).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in (
                "pd.to_datetime",
                "to_datetime",
            ):
                call_src = ast.unparse(node)
                if any(col in call_src for col in date_cols):
                    violations.append(f"{rel}:{node.lineno}: use core.parsing.normalize_trade_date")
    assert not violations, (
        "Raw pd.to_datetime on date columns in src/ (use core.parsing.normalize_trade_date):\n"
        + "\n".join(violations)
    )


def test_review_metrics_reexports_core_max_drawdown() -> None:
    """SSOT guard: review.metrics.max_drawdown must be core.metrics.max_drawdown."""
    from etf_strategy_admission.core.metrics import max_drawdown as core_mdd
    from etf_strategy_admission.review.metrics import max_drawdown as review_mdd

    assert review_mdd is core_mdd


def test_no_implicit_encoding_in_text_io() -> None:
    """Require explicit encoding= on Path.read_text/write_text across src/, tools/, scripts/."""
    repo_root = Path(__file__).resolve().parents[2]
    scan_roots = (PACKAGE_ROOT, repo_root / "tools", repo_root / "scripts")
    violations: list[str] = []
    for root in scan_roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(repo_root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"read_text", "write_text"}
                ):
                    kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                    if "encoding" not in kw_names:
                        violations.append(f"{rel}:{node.lineno}")
    assert violations == [], (
        "All read_text()/write_text() calls must specify encoding='utf-8':\n"
        + "\n".join(violations)
    )


def test_core_never_imports_etf_strategy_lab() -> None:
    """Core package must stay strictly independent of etf_strategy_lab."""
    violations: list[str] = []
    for py_file in sorted(p for p in PACKAGE_ROOT.rglob("*.py") if "__pycache__" not in p.parts):
        rel = py_file.relative_to(PACKAGE_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "etf_strategy_lab" or node.module.startswith("etf_strategy_lab."):
                    violations.append(f"{rel}:{node.lineno}: {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "etf_strategy_lab" or alias.name.startswith(
                        "etf_strategy_lab."
                    ):
                        violations.append(f"{rel}:{node.lineno}: {alias.name}")
    assert violations == [], "Core must not import etf_strategy_lab:\n" + "\n".join(violations)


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


def test_no_unqualified_json_dumps_in_production_modules() -> None:
    """Prevent silent NaN/Infinity JSON emission across src/, tools/, and scripts/."""
    repo_root = Path(__file__).resolve().parents[2]
    scan_roots = (PACKAGE_ROOT, repo_root / "tools", repo_root / "scripts")
    violations: list[str] = []
    for root in scan_roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(repo_root).as_posix()
            if rel == "src/etf_strategy_admission/core/io.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"dumps", "dump"}
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "json"
                ):
                    kw_map = {kw.arg: ast.unparse(kw.value) for kw in node.keywords if kw.arg}
                    if kw_map.get("allow_nan") != "False":
                        violations.append(f"{rel}:{node.lineno}")
    assert violations == [], (
        "Production/tooling modules must pass allow_nan=False to json.dumps/dump "
        "(or use core.io.write_json_atomic) to reject NaN/Infinity emission:\n"
        + "\n".join(violations)
    )


def test_no_raw_pd_read_csv_in_src() -> None:
    """Forbid raw pd.read_csv() in src/ outside core/io.py to preserve leading-zero codes."""
    repo_root = Path(__file__).resolve().parents[2]
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(repo_root).as_posix()
        if rel == "src/etf_strategy_admission/core/io.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read_csv"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"pd", "pandas"}
            ):
                kw_map = {kw.arg: ast.unparse(kw.value) for kw in node.keywords if kw.arg}
                if kw_map.get("dtype") != "CODE_COLUMN_DTYPES":
                    violations.append(f"{rel}:{node.lineno}")
    assert violations == [], (
        "Production modules must use core.io.read_table instead of raw pd.read_csv:\n"
        + "\n".join(violations)
    )


def test_shell_scripts_do_not_unconditionally_copy_removed_v3_paths() -> None:
    """Prevent v3.0.0 split regressions where tools/*.sh copies removed strategies/ or scripts."""
    repo_root = Path(__file__).resolve().parents[2]
    tools_dir = repo_root / "tools"
    violations: list[str] = []
    for sh_path in sorted(tools_dir.glob("*.sh")):
        lines = sh_path.read_text(encoding="utf-8").splitlines()
        for idx, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            prev = lines[idx - 2].strip() if idx >= 2 else ""
            if "refresh_strategy_wheels.sh" in stripped and not (
                stripped.startswith("if ") or prev.startswith("if [ -f")
            ):
                violations.append(
                    f"{sh_path.relative_to(repo_root)}:{idx}: unguarded refresh_strategy_wheels.sh"
                )
            if (
                "rsync" in stripped
                and '"/strategies"' in stripped.replace("$REPO_ROOT/strategies", '"/strategies"')
                and not prev.startswith("if [ -d")
            ):
                violations.append(
                    f"{sh_path.relative_to(repo_root)}:{idx}: unguarded strategies/ rsync"
                )
    assert violations == [], "Unconditional references to removed v3.0.0 paths:\n" + "\n".join(
        violations
    )


def test_no_raw_to_datetime_on_effective_date_columns_in_src() -> None:
    """Forbid raw pd.to_datetime() on effective_from/effective_to/as_of_date columns in src/."""
    repo_root = Path(__file__).resolve().parents[2]
    target_cols = {"effective_from", "effective_to", "as_of_date"}
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(repo_root).as_posix()
        if rel == "src/etf_strategy_admission/core/parsing.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "to_datetime"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"pd", "pandas"}
                and node.args
            ):
                arg_src = ast.unparse(node.args[0])
                if any(f'"{col}"' in arg_src or f"'{col}'" in arg_src for col in target_cols):
                    violations.append(f"{rel}:{node.lineno}: {ast.unparse(node)}")
    assert violations == [], (
        "Production modules must use core.parsing.normalize_trade_date on "
        "effective_from/effective_to/as_of_date columns:\n" + "\n".join(violations)
    )


def test_shell_scripts_use_strict_json_and_no_fragile_sed_manifest_parsing() -> None:
    """Ensure tools/*.sh and scripts/*.sh use strict JSON (allow_nan=False/parse_constant)
    and avoid fragile sed extraction of release_manifest.json fields."""
    repo_root = Path(__file__).resolve().parents[2]
    violations: list[str] = []
    for folder in ("tools", "scripts"):
        for sh_path in sorted((repo_root / folder).glob("*.sh")):
            rel = sh_path.relative_to(repo_root).as_posix()
            for idx, line in enumerate(sh_path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if ("json.load(" in stripped or "json.loads(" in stripped) and (
                    "parse_constant" not in stripped
                ):
                    violations.append(f"{rel}:{idx}: json.load(s) missing parse_constant")
                if ("json.dump(" in stripped or "json.dumps(" in stripped) and (
                    "allow_nan=False" not in stripped
                ):
                    violations.append(f"{rel}:{idx}: json.dump(s) missing allow_nan=False")
                if 'export ETF_ADMISSION_RELEASE_ID="$(sed ' in stripped:
                    violations.append(f"{rel}:{idx}: fragile sed parsing of release_manifest.json")
                if re.match(r'^(?:local|export)\s+[A-Za-z_][A-Za-z0-9_]*="?\$\(', stripped):
                    violations.append(f"{rel}:{idx}: SC2155 masks command exit code")
    assert violations == [], "Shell script JSON/manifest guard violations:\n" + "\n".join(
        violations
    )


def test_no_non_atomic_state_or_replay_writes_outside_staging() -> None:
    """Forbid direct non-atomic .to_parquet()/.write_text() in runtime/state/ and replay export."""
    repo_root = Path(__file__).resolve().parents[2]
    targets = list(sorted((PACKAGE_ROOT / "runtime" / "state").rglob("*.py"))) + [
        repo_root / "scripts" / "build_paper_book_from_run.py"
    ]
    violations: list[str] = []
    for path in targets:
        if "__pycache__" in path.parts or not path.is_file():
            continue
        rel = path.relative_to(repo_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "to_parquet":
                    arg_src = ast.unparse(node.args[0]) if node.args else ""
                    if "staging" not in arg_src:
                        violations.append(f"{rel}:{node.lineno}: non-atomic to_parquet({arg_src})")
                elif node.func.attr == "write_text":
                    recv_src = ast.unparse(node.func.value)
                    if "temporary" not in recv_src and "staging" not in recv_src:
                        violations.append(f"{rel}:{node.lineno}: non-atomic {recv_src}.write_text")
    assert violations == [], "Non-atomic persistence writes found:\n" + "\n".join(violations)
