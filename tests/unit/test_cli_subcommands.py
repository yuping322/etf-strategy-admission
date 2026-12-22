"""Tests for the decomposed ``etf_strategy_admission.cli`` subcommand package."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from etf_strategy_admission import cli
from etf_strategy_admission.cli import (
    admission_cmd,
    common,
    eval_cmd,
    gov_cmd,
    paper_cmd,
    research_cmd,
)

EXPECTED_SUBCOMMANDS = frozenset(
    {
        # L1 evaluation / admission / periodic
        "admit-check",
        "passport-verify",
        "validate-card",
        "evaluate",
        "evaluation-freeze",
        "periodic-review",
        "trial-census",
        "activation-plan",
        # L1 governance / registry / lockbox / supply-chain
        "lifecycle-approve",
        "lockbox-approve",
        "data-governance-signoff",
        "data-governance-policy-approve",
        "data-bundle-policy-verify",
        "data-bundle-lock",
        "data-bundle-verify",
        "data-source-verify",
        "data-bundle-export",
        "dependency-verify",
        "dependency-lock",
        "registry-lock",
        "registry-verify",
        "evidence-verify",
        "strategy-wheel-lock",
        "strategy-wheel-verify",
        "strategy-freeze",
        "forward-eligibility-verify",
        "golden-forward-prepare",
        # L2 research / backtest / equivalence
        "portfolio-backtest",
        "equivalence-verify",
        "equivalence-approve",
        # L3 daily paper / forward
        "paper-session",
        "paper-settle",
        "paper-replay",
        "daily-paper-run",
        "daily-paper-report",
        "forward-book-replay",
        "forward-periodic-review",
    }
)


def _parser_choices(parser: argparse.ArgumentParser) -> set[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices.keys())
    return set()


def test_cli_package_registers_all_subcommands_without_overlap() -> None:
    module_sets = [
        set(admission_cmd.HANDLERS),
        set(eval_cmd.HANDLERS),
        set(gov_cmd.HANDLERS),
        set(research_cmd.HANDLERS),
        set(paper_cmd.HANDLERS),
    ]
    all_handlers: set[str] = set()
    for mod_set in module_sets:
        assert all_handlers.isdisjoint(mod_set)
        all_handlers |= mod_set

    parser_choices = _parser_choices(cli.build_parser())
    assert parser_choices == EXPECTED_SUBCOMMANDS
    assert set(cli.HANDLERS) == EXPECTED_SUBCOMMANDS
    assert all_handlers == EXPECTED_SUBCOMMANDS


def test_cli_package_contains_no_bare_print_calls() -> None:
    cli_dir = Path(cli.__file__).parent
    py_files = sorted(cli_dir.glob("*.py"))
    assert {p.name for p in py_files} == {
        "__init__.py",
        "__main__.py",
        "admission_cmd.py",
        "common.py",
        "eval_cmd.py",
        "gov_cmd.py",
        "paper_cmd.py",
        "research_cmd.py",
    }
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        assert "print(" not in text, f"unexpected bare print() in {path.name}"


def test_common_parse_dataset_schemas_and_emitters(capsys: pytest.CaptureFixture[str]) -> None:
    assert common.parse_dataset_schemas(["bars=v2", "meta=v1"]) == {"bars": "v2", "meta": "v1"}
    with pytest.raises(SystemExit, match="NAME=VERSION"):
        common.parse_dataset_schemas(["invalid_entry"])

    common.emit_text("hello")
    common.emit_json({"b": 1, "a": 2}, indent=None, sort_keys=True)
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0] == "hello"
    assert json.loads(lines[1]) == {"a": 2, "b": 1}
    assert lines[1] == '{"a": 2, "b": 1}'


def test_cli_dispatch_unknown_command_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeParser:
        def parse_args(self, argv: list[str] | None = None) -> argparse.Namespace:
            return argparse.Namespace(command="nonexistent-cmd")

    monkeypatch.setattr(cli, "build_parser", _FakeParser)
    with pytest.raises(SystemExit, match="unknown command: nonexistent-cmd"):
        cli.main([])


def test_cli_monkeypatch_passthrough_for_eval_and_paper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli,
        "verify_installed_release",
        lambda lock, artifact_path=None: {"status": "PASS", "artifact": str(artifact_path)},
    )
    monkeypatch.setattr(cli, "load_lock", lambda p: {"lock": str(p)})
    rc = cli.main(["dependency-verify", "--lock", str(tmp_path / "lock.yaml")])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "PASS"

    monkeypatch.setattr(cli, "replay_paper_book", lambda _: {"status": "PASS", "issues": []})
    rc_replay = cli.main(["paper-replay", "--book-root", str(tmp_path)])
    assert rc_replay == 0
    assert json.loads(capsys.readouterr().out)["status"] == "PASS"
