"""Single-file strategy entrypoint registry."""

from __future__ import annotations

import importlib
import importlib.metadata
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from .cards import load_card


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


def discover_strategy_registry(project_root: Path, metadata: pd.DataFrame) -> StrategyRegistry:
    """Discover self-contained strategy bundles under ``strategies/``.

    A bundle owns its card, profiles, data requirements and strategy module.
    The admission core only knows the function entrypoint protocol and never contains a list
    of strategy classes.
    """
    root = project_root / "strategies"
    # Workspace source bundles are not installed as part of the core wheel.
    # Production uses separately installed strategy wheels; local fixture runs
    # need the project root on the import path to resolve the same entrypoint.
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    registry = StrategyRegistry()
    if not root.exists():
        return registry
    for card_path in sorted(root.rglob("strategy.yaml")):
        card = load_card(card_path)
        ownership = card.raw.get("ownership", {})
        entrypoint = str(
            ownership.get("strategy_entrypoint", ownership.get("builder_entrypoint", ""))
        )
        import_root = _find_import_root(card_path, root, entrypoint)
        if str(import_root) not in sys.path:
            sys.path.insert(0, str(import_root))
        strategy_obj = _load_entrypoint(entrypoint)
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


def _load_entrypoint(entrypoint: str) -> Any:
    if not entrypoint or ":" not in entrypoint:
        raise ValueError(f"strategy entrypoint must be module:attribute: {entrypoint!r}")
    module_name, attribute = entrypoint.split(":", 1)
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
