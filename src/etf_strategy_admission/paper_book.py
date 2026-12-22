"""Backward-compatible facade for legacy paper book replay and T/T+1 sessions."""

from __future__ import annotations

from .runtime.state.legacy_replay import (
    PaperBookConfig,
    _atomic_frame,
    _hash_frame,
    _session_path,
    _verify_book_config,
    forward_state,
    init_paper_book,
    replay_paper_book,
    settle_forward_plan,
    settle_t1_session,
    write_forward_plan,
    write_forward_state,
    write_paper_session,
    write_t_session,
)

__all__ = [
    "PaperBookConfig",
    "_atomic_frame",
    "_hash_frame",
    "_session_path",
    "_verify_book_config",
    "forward_state",
    "init_paper_book",
    "replay_paper_book",
    "settle_forward_plan",
    "settle_t1_session",
    "write_forward_plan",
    "write_forward_state",
    "write_paper_session",
    "write_t_session",
]
