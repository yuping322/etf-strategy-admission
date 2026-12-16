"""Non-interactive structured AI judge adapter.

The adapter accepts an optional command supplied by the runtime environment.
The command receives one JSON document on stdin and must return one JSON
object. No shell is used. A missing command uses the deterministic evidence
judge as a reproducible local model; malformed, timed-out or low-confidence
model output is a hard block rather than a request for human review.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shlex
import subprocess
from typing import Any

from .artifacts import sha256_json


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


def run_structured_judge(
    payload: dict[str, Any],
    *,
    technical_status: str,
    technical_blocks: list[str],
) -> dict[str, Any]:
    command_text = os.environ.get("ETF_AI_JUDGE_COMMAND", "").strip()
    min_confidence_raw = os.environ.get("ETF_AI_MIN_CONFIDENCE", "0.90")
    try:
        min_confidence = float(min_confidence_raw)
        invalid_min_confidence = not (
            math.isfinite(min_confidence) and 0.0 <= min_confidence <= 1.0
        )
    except ValueError:
        min_confidence = 1.0
        invalid_min_confidence = True
    prompt_sha256 = sha256_json(
        {
            "schema": "etf_ai_judge_input/1.0",
            "payload": payload,
            "technical_status": technical_status,
            "technical_blocks": list(technical_blocks),
            "technical_blocks_are_authoritative": True,
        }
    )
    if not command_text:
        decision = "PASS" if technical_status == "PASS" else "BLOCK"
        if invalid_min_confidence:
            decision = "BLOCK"
        return {
            "engine": "deterministic_evidence_judge_v1",
            "model_id": "deterministic-rule-judge-v1",
            "prompt_sha256": prompt_sha256,
            "decision": decision,
            "confidence": 1.0 if decision == "PASS" else 0.0,
            "findings": list(technical_blocks)
            + (["ai_judge_min_confidence_invalid"] if invalid_min_confidence else []),
            "response_sha256": sha256_json(
                {
                    "decision": decision,
                    "blocks": technical_blocks,
                    "invalid_min_confidence": invalid_min_confidence,
                }
            ),
            "adapter_status": "LOCAL_DETERMINISTIC",
        }
    try:
        timeout_seconds = float(os.environ.get("ETF_AI_JUDGE_TIMEOUT_SECONDS", "120"))
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("invalid timeout")
        completed = subprocess.run(
            shlex.split(command_text),
            input=json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False),
            text=True,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {
            "engine": "external_structured_ai_judge_v1",
            "model_id": os.environ.get("ETF_AI_JUDGE_MODEL", "external-command"),
            "prompt_sha256": prompt_sha256,
            "decision": "BLOCK",
            "confidence": 0.0,
            "findings": [f"ai_judge_unavailable:{type(exc).__name__}"],
            "response_sha256": "",
            "adapter_status": "BLOCKED",
        }
    response_text = completed.stdout.strip()
    malformed_response = False
    try:
        response = json.loads(response_text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        response = {}
        malformed_response = True
    if not isinstance(response, dict):
        response = {}
        malformed_response = True
    decision = str(response.get("decision", "BLOCK")).upper()
    confidence = response.get("confidence", 0.0)
    confidence_invalid = False
    if isinstance(confidence, bool) or confidence is None:
        confidence_value = 0.0
        confidence_invalid = True
    else:
        try:
            confidence_value = float(confidence)
        except (TypeError, ValueError):
            confidence_value = 0.0
            confidence_invalid = True
    if not math.isfinite(confidence_value) or not 0.0 <= confidence_value <= 1.0:
        confidence_value = 0.0
        confidence_invalid = True
    findings = response.get("findings", [])
    if not isinstance(findings, list):
        findings = ["ai_judge_findings_malformed"]
    findings = [str(item) for item in findings]
    if malformed_response:
        decision = "BLOCK"
        findings.append("ai_judge_response_malformed")
    if completed.returncode != 0:
        decision = "BLOCK"
        findings.append(f"ai_judge_exit_code:{completed.returncode}")
    if decision not in {"PASS", "BLOCK"}:
        decision = "BLOCK"
        findings.append("ai_judge_decision_malformed")
    if confidence_invalid:
        decision = "BLOCK"
        findings.append("ai_judge_confidence_invalid")
    elif confidence_value < min_confidence:
        decision = "BLOCK"
        findings.append("ai_judge_confidence_below_minimum")
    if technical_status != "PASS":
        decision = "BLOCK"
        findings.extend(technical_blocks)
    if invalid_min_confidence:
        decision = "BLOCK"
        findings.append("ai_judge_min_confidence_invalid")
    return {
        "engine": "external_structured_ai_judge_v1",
        "model_id": os.environ.get("ETF_AI_JUDGE_MODEL", "external-command"),
        "prompt_sha256": prompt_sha256,
        "decision": decision,
        "confidence": confidence_value,
        "findings": sorted(set(findings)),
        "response_sha256": hashlib.sha256(response_text.encode("utf-8")).hexdigest()
        if response_text
        else "",
        "adapter_status": "PASS" if decision == "PASS" else "BLOCKED",
    }


__all__ = ["run_structured_judge"]
