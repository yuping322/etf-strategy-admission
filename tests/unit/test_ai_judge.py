from __future__ import annotations

from etf_strategy_admission.ai_judge import run_structured_judge


def test_local_ai_judge_is_non_interactive_and_respects_hard_blocks(monkeypatch) -> None:
    monkeypatch.delenv("ETF_AI_JUDGE_COMMAND", raising=False)
    result = run_structured_judge({}, technical_status="PASS", technical_blocks=[])
    assert result["decision"] == "PASS"
    assert result["adapter_status"] == "LOCAL_DETERMINISTIC"

    blocked = run_structured_judge(
        {}, technical_status="BLOCK", technical_blocks=["pit_violation"]
    )
    assert blocked["decision"] == "BLOCK"
    assert "pit_violation" in blocked["findings"]


def test_external_ai_command_failure_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("ETF_AI_JUDGE_COMMAND", "/bin/false")
    result = run_structured_judge({}, technical_status="PASS", technical_blocks=[])
    assert result["decision"] == "BLOCK"
    assert result["adapter_status"] == "BLOCKED"


def test_invalid_confidence_configuration_fails_closed(monkeypatch) -> None:
    monkeypatch.delenv("ETF_AI_JUDGE_COMMAND", raising=False)
    monkeypatch.setenv("ETF_AI_MIN_CONFIDENCE", "not-a-number")
    result = run_structured_judge({}, technical_status="PASS", technical_blocks=[])
    assert result["decision"] == "BLOCK"
    assert "ai_judge_min_confidence_invalid" in result["findings"]
