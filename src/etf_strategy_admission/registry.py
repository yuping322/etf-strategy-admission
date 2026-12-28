"""Single-file strategy entrypoint registry."""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import importlib.util
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from .cards import load_card

logger = logging.getLogger(__name__)

class StrategyEntrypoint(Protocol):
    def __call__(self, request: object) -> object:
        """Return an IntentBuildResult from one StrategyRequest."""


@dataclass(frozen=True)
class RegisteredStrategy:
    strategy_id: str
    version: str
    card_path: Path
    strategy: StrategyEntrypoint
    bundle_root: Path | None = None
    profile_paths: dict[str, Path] | None = None
    data_requirements_path: Path | None = None
    strategy_entrypoint: str = ""

    def profile_path(self, profile_id: str) -> Path | None:
        if not self.profile_paths:
            return None
        return self.profile_paths.get(profile_id)


class StrategyRegistry:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str], RegisteredStrategy] = {}

    def register(self, item: RegisteredStrategy) -> None:
        key = (item.strategy_id, item.version)
        if key in self._items:
            raise ValueError(f"strategy already registered: {key}")
        self._items[key] = item

    def resolve(self, strategy_id: str, version: str) -> RegisteredStrategy:
        try:
            return self._items[(strategy_id, version)]
        except KeyError as exc:
            raise KeyError(f"unknown strategy: {strategy_id}/{version}") from exc

    def list(self) -> list[RegisteredStrategy]:
        return sorted(self._items.values(), key=lambda item: (item.strategy_id, item.version))


def discover_strategy_registry(
    project_root: Path,
    metadata: pd.DataFrame,
    *,
    strategy_root: Path | None = None,
) -> StrategyRegistry:
    """Discover self-contained strategy bundles under ``strategies/``.

    A bundle owns its card, profiles, data requirements and strategy module.
    The admission core only knows the function entrypoint protocol and never contains a list
    of strategy classes.  Modules are loaded in isolation via
    :func:`importlib.util.spec_from_file_location` without mutating ``sys.path``.
    """
    root = strategy_root.resolve() if strategy_root is not None else (project_root / "strategies")
    registry = StrategyRegistry()
    if not root.exists():
        if strategy_root is not None:
            raise FileNotFoundError(f"strategy_root directory not found: {root}")
        return registry
    for card_path in sorted(root.rglob("strategy.yaml")):
        card = load_card(card_path)
        ownership = card.raw.get("ownership", {})
        entrypoint = str(
            ownership.get("strategy_entrypoint", ownership.get("builder_entrypoint", ""))
        )
        module_name = entrypoint.split(":", 1)[0] if ":" in entrypoint else ""
        module_file = (
            _resolve_module_file(card_path, root, project_root, module_name)
            if module_name
            else None
        )
        strategy_obj = _load_entrypoint(entrypoint, module_file=module_file)
        strategy = _prepare_entrypoint(strategy_obj, dict(card.raw), metadata)
        bundle_root = card_path.parent
        profiles = {path.stem: path for path in sorted((bundle_root / "profiles").glob("*.yaml"))}
        requirements_path = bundle_root / "data_requirements.yaml"
        registry.register(
            RegisteredStrategy(
                strategy_id=card.strategy_id,
                version=card.version,
                card_path=card_path,
                strategy=strategy,
                bundle_root=bundle_root,
                profile_paths=profiles,
                data_requirements_path=requirements_path if requirements_path.exists() else None,
                strategy_entrypoint=entrypoint,
            )
        )
    return registry


def discover_installed_strategy_registry(metadata: pd.DataFrame) -> StrategyRegistry:
    """Discover strategy wheels through the stable entry-point group.

    Installed bundles carry their Card, profiles and data requirements as
    package resources.  This path is used outside the source workspace; the
    source scanner above remains useful for deterministic local fixtures.
    """
    registry = StrategyRegistry()
    entrypoints = importlib.metadata.entry_points()
    selected = entrypoints.select(group="etf_strategy_admission.intent_builders")
    for entrypoint in sorted(selected, key=lambda item: item.name):
        strategy_obj = entrypoint.load()
        package_root = _installed_bundle_root(entrypoint)
        card_path = package_root / "strategy.yaml"
        card = load_card(card_path)
        strategy = _prepare_entrypoint(strategy_obj, dict(card.raw), metadata)
        profiles = {path.stem: path for path in sorted((package_root / "profiles").glob("*.yaml"))}
        requirement_path = package_root / "data_requirements.yaml"
        registry.register(
            RegisteredStrategy(
                strategy_id=card.strategy_id,
                version=card.version,
                card_path=card_path,
                strategy=strategy,
                bundle_root=package_root,
                profile_paths=profiles,
                data_requirements_path=requirement_path if requirement_path.exists() else None,
                strategy_entrypoint=entrypoint.value,
            )
        )
    return registry


def _find_import_root(card_path: Path, strategy_root: Path, entrypoint: str = "") -> Path:
    module_name = entrypoint.split(":", 1)[0].rsplit(".", 1)[-1]
    if module_name:
        for parent in (card_path.parent, card_path.parent.parent):
            if (parent / f"{module_name}.py").exists():
                return parent
    for parent in (card_path.parent, *card_path.parents):
        if (parent / "pyproject.toml").exists():
            return parent
        if parent == strategy_root.parent:
            break
    return strategy_root


def _resolve_module_file(
    card_path: Path,
    strategy_root: Path,
    project_root: Path,
    module_name: str,
) -> Path | None:
    parts = [part for part in module_name.split(".") if part]
    if not parts:
        return None
    import_root = _find_import_root(card_path, strategy_root, f"{module_name}:_")
    search_roots = (
        card_path.parent,
        card_path.parent.parent,
        import_root,
        strategy_root,
        project_root,
    )
    seen: set[Path] = set()
    for base in search_roots:
        resolved_base = base.resolve()
        if resolved_base in seen:
            continue
        seen.add(resolved_base)
        file_candidate = (resolved_base / Path(*parts)).with_suffix(".py")
        if file_candidate.is_file():
            return file_candidate
        pkg_candidate = resolved_base / Path(*parts) / "__init__.py"
        if pkg_candidate.is_file():
            return pkg_candidate
    return None


def _load_entrypoint(entrypoint: str, *, module_file: Path | None = None) -> Any:
    if not entrypoint or ":" not in entrypoint:
        raise ValueError(f"strategy entrypoint must be module:attribute: {entrypoint!r}")
    module_name, attribute = entrypoint.split(":", 1)
    if module_file is not None:
        resolved_file = module_file.resolve()
        digest = hashlib.sha256(str(resolved_file).encode("utf-8")).hexdigest()[:12]
        safe_name = module_name.replace(".", "_")
        isolated_name = f"_etf_strategy_isolated_{digest}_{safe_name}"
        spec = importlib.util.spec_from_file_location(isolated_name, resolved_file)
        if spec is None or spec.loader is None:
            raise ValueError(f"unable to load strategy module from {resolved_file}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[isolated_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(isolated_name, None)
            raise
    else:
        module = importlib.import_module(module_name)
    try:
        return getattr(module, attribute)
    except AttributeError as exc:
        raise ValueError(f"strategy entrypoint not found: {entrypoint}") from exc


def _prepare_entrypoint(
    entrypoint: Any, raw_card: dict[str, Any], metadata: pd.DataFrame
) -> StrategyEntrypoint:
    """Load a function entrypoint, retaining a narrow legacy fixture adapter."""
    if not isinstance(entrypoint, type) and callable(entrypoint):
        return entrypoint
    if not isinstance(entrypoint, type):
        raise TypeError("strategy entrypoint must be a callable or legacy fixture class")
    signal = raw_card.get("signal_definition", {})
    try:
        legacy = entrypoint(metadata)
    except TypeError as first_error:
        weights = signal.get("weights")
        if not isinstance(weights, dict):
            raise first_error
        legacy = entrypoint({str(key): float(value) for key, value in weights.items()}, metadata)

    if not hasattr(legacy, "build"):
        raise TypeError("legacy strategy class must expose build(runtime, context, data)")

    def invoke(request: object) -> object:
        from .strategy_api import StrategyRequest

        if not isinstance(request, StrategyRequest):
            raise TypeError("strategy entrypoint expects StrategyRequest")
        return legacy.build(request.runtime, request.context, request.data)

    return invoke


def _installed_bundle_root(entrypoint: Any) -> Path:
    module_name = str(
        getattr(entrypoint, "module", "") or str(getattr(entrypoint, "value", "")).split(":", 1)[0]
    )
    if module_name:
        try:
            mod = importlib.import_module(module_name)
            mod_file = getattr(mod, "__file__", None)
            if mod_file:
                mod_dir = Path(mod_file).resolve().parent
                if (mod_dir / "strategy.yaml").is_file():
                    return mod_dir
                if (mod_dir.parent / "strategy.yaml").is_file():
                    return mod_dir.parent
        except (ImportError, OSError, ValueError, AttributeError) as exc:
            logger.debug("Strategy module path lookup fell back for %s: %s", module_name, exc)
    distribution = getattr(entrypoint, "dist", None)
    if distribution is None:
        raise ValueError(f"installed strategy entrypoint has no distribution: {entrypoint}")
    files = distribution.files or ()
    candidates = [item for item in files if Path(str(item)).name == "strategy.yaml"]
    root_candidates = [item for item in candidates if len(Path(str(item)).parts) == 1]
    if len(root_candidates) == 1:
        return Path(str(distribution.locate_file(root_candidates[0]))).parent
    formal_candidates = [item for item in candidates if "fixtures" not in Path(str(item)).parts]
    if len(formal_candidates) == 1:
        return Path(str(distribution.locate_file(formal_candidates[0]))).parent
    if len(candidates) != 1:
        raise ValueError(
            "installed strategy distribution must contain exactly one "
            f"strategy.yaml: {entrypoint.name}"
        )
    return Path(str(distribution.locate_file(candidates[0]))).parent
