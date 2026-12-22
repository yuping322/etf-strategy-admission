"""Backward-compatible facade for legacy paper session persistence."""

from __future__ import annotations

from .runtime.state.legacy_replay import _hash_frame, write_paper_session

__all__ = ["_hash_frame", "write_paper_session"]
