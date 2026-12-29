"""Pin an N/P experiment and inspect member evidence without granting admission."""

from __future__ import annotations

import json
import sys
from datetime import date
from importlib.metadata import distribution, version
from pathlib import Path

import pandas as pd
import yaml

from etf_strategy_admission.artifacts import sha256_json
from etf_strategy_admission.automated_governance import load_technical_evidence_set
from etf_strategy_admission.core.hashing import sha256_file
from etf_strategy_admission.runtime.paper import load_daily_config

from .coverage import ROOT, read

LOCK = ROOT / "dependency/strategy_registry.lock.yaml"
EXPERIMENT = ROOT / "config/forward/experiment.yaml"
RULES = ROOT / "config/etf_decision_rules/3.0/rules.yaml"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def dump(path, obj):
    with path.open("x", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)


def inventory(root):
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("symlink in archive")
        if path.is_file():
            files[str(path.relative_to(root))] = sha256_file(path)
    return files


def experiment():
    spec = yaml.safe_load(EXPERIMENT.read_text(encoding="utf-8"))
    require(
        spec["candidate"] == "N"
        and spec["control"] == "P"
        and set(spec["members"]) == {"N", "P"}
        and ROOT / spec["rules"] == RULES,
        "unexpected experiment",
    )
    configs = {}
    members = {}
    locked = {
        (x["strategy_id"], x["version"]): x
        for x in yaml.safe_load(LOCK.read_text(encoding="utf-8"))["strategies"]
    }
    for book, name in spec["members"].items():
        cfg = load_daily_config(ROOT / name)
        require(
            cfg.mode == "experimental_paper"
            and cfg.evidence_mode == "engineering"
            and cfg.portfolio_policy
            and cfg.portfolio_policy.parent == ROOT / "config",
            "engineering configuration required",
        )
        policy = yaml.safe_load(cfg.portfolio_policy.read_text(encoding="utf-8"))
        weights = {
            (i["strategy_id"], i["version"]): i["weight"] for i in policy["strategy_weights"]
        }
        require(
            len(weights) == len(cfg.strategies) == len(policy["strategy_weights"])
            and len(set(i.strategy_id for i in cfg.strategies)) == len(weights)
            and abs(sum(weights.values()) - 1) < 1e-10,
            "member count or total weight mismatch",
        )
        for i in cfg.strategies:
            key = i.strategy_id, i.version
            require(i.enabled and i.required and weights[key] == i.allocation, "weight drift")
            digest = locked[key]["profile_sha256"][i.profile_id]
            members[(*key, i.profile_id)] = digest
        configs[book] = cfg
    n, p = configs["N"], configs["P"]
    require(
        n.initial_capital == p.initial_capital
        and n.scenario == p.scenario
        and n.universe_memberships == p.universe_memberships
        and n.decision_timing_version == p.decision_timing_version,
        "execution mismatch",
    )

    def common(cfg):
        raw = yaml.safe_load(cfg.portfolio_policy.read_text(encoding="utf-8"))
        return {k: v for k, v in raw.items() if k not in ("portfolio_id", "strategy_weights")}

    require(common(n) == common(p), "policy mismatch")
    require(
        [(a.strategy_id, a.version, a.profile_id) for a in n.strategies[:3]]
        == [(a.strategy_id, a.version, a.profile_id) for a in p.strategies],
        "non-comparable profiles",
    )
    require(len(members) == 4 and len(n.strategies) == 4 and len(p.strategies) == 3, "not N/P")
    for cfg, expected in ((n, [35, 30, 25, 10]), (p, [45, 30, 25])):
        require(
            [round(i.allocation * 100, 8) for i in cfg.strategies] == expected, "weight mismatch"
        )
    return spec, configs, members


def release():
    spec, configs, _ = experiment()
    paths = [
        EXPERIMENT,
        ROOT / ".github/workflows/forward-daily.yml",
        ROOT / ".github/workflows/forward-rehearsal.yml",
        RULES,
        LOCK,
        ROOT / "dependency/etf_strategy_lab.lock.yaml",
        ROOT / "requirements-qdata.txt",
        ROOT / "uv.lock",
        ROOT / "config/xshg_calendar_overrides.yaml",
        ROOT / "config/instrument_macro_buckets.yaml",
        ROOT / "pyproject.toml",
    ]
    for b, c in configs.items():
        paths.extend([ROOT / spec["members"][b], c.portfolio_policy, c.universe_memberships])
    for base in ("src/etf_strategy_admission", "tools/forward"):
        paths.extend(p for p in (ROOT / base).rglob("*.py") if not p.with_suffix("").is_dir())
    files = {str(p.relative_to(ROOT)): sha256_file(p) for p in paths}
    commits = {
        "etf-strategy-lab": yaml.safe_load(
            (ROOT / "dependency/etf_strategy_lab.lock.yaml").read_text(encoding="utf-8")
        )["commit_sha"],
        "quant-data-platform": (ROOT / "requirements-qdata.txt")
        .read_text(encoding="utf-8")
        .strip()
        .rsplit("@", 1)[-1],
    }
    for name, commit in commits.items():
        origin = read(
            next(
                Path(f.locate())
                for f in (distribution(name).files or ())
                if f.name == "direct_url.json" and f.parent.name.endswith(".dist-info")
            )
        )
        require(
            origin.get("vcs_info", {}).get("commit_id") == commit, f"unverified install: {name}"
        )
    payload = dict(
        commits=commits,
        files=files,
        python=sys.version.split()[0],
        packages={
            name: version(name)
            for name in (
                "pandas",
                "numpy",
                "pyarrow",
                "exchange-calendars",
                "etf-strategy-lab",
                "quant-data-platform",
            )
        },
    )
    return dict(payload, release_sha256=sha256_json(payload))


PIECES = (
    "candidate_report",
    "data_policy",
    "equivalence_audit",
    "ai_audit",
    "trial_census",
    "trial_matrix",
    "freeze",
    "eligibility",
    "release_manifest",
)


def local_file(base, relative):
    p = Path(relative)
    require(
        not p.is_absolute() and "latest" not in p.parts and ".." not in p.parts,
        "untrusted evidence path",
    )
    resolved = (base / p).resolve()
    require(
        resolved.is_relative_to(base.resolve()) and "latest" not in resolved.parts,
        "outside evidence root",
    )
    return resolved


def validate_member(folder, key, profile_sha, day, release_sha, bundle_id):
    manifest = folder / "technical_evidence_set.json"
    data = read(manifest)
    require(set(data["artifacts"]) == set(PIECES), "nine required artifacts")
    for item in data["artifacts"].values():
        local_file(folder, item["path"])
    evidence, paths = load_technical_evidence_set(manifest)
    require(
        (evidence["strategy_id"], evidence["strategy_version"]) == key[:2], "member identity drift"
    )
    identity = {k: v for k, v in evidence.items() if k not in {"created_at", "evidence_set_id"}}
    require(sha256_json(identity)[:20] == evidence["evidence_set_id"], "evidence identity mismatch")
    from etf_strategy_admission.governance.automated import _trial_matrix_receipt

    _, issues = _trial_matrix_receipt(paths["trial_matrix"], read(paths["trial_census"]))
    require(not issues, str(issues))
    records = {n: read(p) for n, p in paths.items() if n != "trial_matrix"}
    freeze = records["freeze"]
    eligibility = records["eligibility"]
    baseline = read(folder / "baseline.json")
    for item in [baseline, records["candidate_report"], records["trial_census"]]:
        require(
            (item.get("strategy_id"), item.get("strategy_version"), item.get("profile_id")) == key,
            "missing or incorrect member identity",
        )
    require(
        baseline["status"] == "COMPLETE"
        and baseline["decision"] in ("PASS", "PROMOTE")
        and baseline["profile_sha256"] == profile_sha
        and baseline["rule_sha256"] == sha256_file(RULES)
        and baseline["execution"] == "paper_next_open_v2",
        "invalid baseline",
    )
    for name in ["run_manifest", "decision_file", "snapshot_manifest"]:
        src = local_file(folder, baseline[name])
        require(sha256_file(src) == baseline[name + "_sha256"], "baseline source drift")
        original = read(src)
        if name != "snapshot_manifest":
            require(
                all(
                    original[k] == baseline[k]
                    for k in ("strategy_id", "strategy_version", "profile_id", "run_id")
                ),
                "wrong baseline run",
            )
        if name == "decision_file":
            require(original["decision"] == baseline["decision"], "decision mismatch")
    require(
        sha256_file(folder / "baseline.json") == freeze["baseline_run_sha256"]
        and freeze["dependency_hashes"]["profile_sha256"] == profile_sha,
        "baseline mismatch",
    )
    for name, field in [
        ("data_policy", "data_policy"),
        ("equivalence_audit", "equivalence_audit"),
        ("trial_matrix", "trial_matrix"),
        ("trial_census", "trial_census"),
        ("release_manifest", "release_manifest"),
    ]:
        require(freeze[field + "_sha256"] == sha256_file(paths[name]), "freeze artifact mismatch")
    require(
        eligibility["allowed"] is True
        and eligibility["evidence_class"] == "automated"
        and eligibility["freeze_sha256"] == sha256_file(paths["freeze"])
        and eligibility["freeze_id"] == freeze["freeze_id"]
        and not any(x.get("hard_blocks") for x in [freeze, eligibility, evidence])
        and records["equivalence_audit"]["decision"] == "verified"
        and records["ai_audit"]["audit_status"] == "PASS"
        and records["data_policy"]["technical_status"] == freeze["technical_status"] == "PASS",
        "blocked member",
    )
    require(
        date.fromisoformat(eligibility["valid_from"])
        <= day
        <= date.fromisoformat(eligibility["valid_until"])
        and day
        > max(date.fromisoformat(freeze[k]) for k in ["forward_start_after", "observed_through"]),
        "expired or before cutoff",
    )
    require(
        release_sha
        and bundle_id
        and records["data_policy"]["bundle_id"] == bundle_id
        and records["release_manifest"]["release_sha256"]
        == eligibility["release_sha256"]
        == release_sha,
        "unbound day or release",
    )
    return [sha256_file(paths[k]) for k in ["release_manifest", "data_policy"]]


def gaps(root, day, release_sha=None, bundle_id=None):
    spec, configs, members = experiment()
    rows = []
    common = []
    for key, digest in members.items():
        sid, ver, profile = key
        folder = root / sid / ver / profile
        missing = []
        error = ""
        proof = ""
        try:
            require(folder.resolve().is_relative_to(root.resolve()), "member path escape")
            if folder.exists():
                proof = sha256_json(inventory(folder))
            if not (folder / "technical_evidence_set.json").is_file():
                missing = ["technical_evidence_set", *PIECES]
            else:
                obj = read(folder / "technical_evidence_set.json")
                for k in PIECES:
                    item = obj.get("artifacts", {}).get(k)
                    if not item or not local_file(folder, item["path"]).is_file():
                        missing.append(k)
            if not (folder / "baseline.json").is_file():
                missing.append("baseline")
            if not missing:
                common.append(validate_member(folder, key, digest, day, release_sha, bundle_id))
        except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
            error = str(exc)
        rows.append(
            dict(
                strategy_id=sid,
                version=ver,
                profile_id=profile,
                profile_sha256=digest,
                evidence_digest=proof,
                books=",".join(
                    b for b, c in configs.items() if sid in [a.strategy_id for a in c.strategies]
                ),
                path="/".join(key),
                missing_or_unproven=",".join(missing),
                error=error,
                member_status="INVALID" if error else "MISSING" if missing else "CHECKED",
                portfolio_status="MEMBER_CHECK_ONLY",
            )
        )
    if common and any(x != common[0] for x in common):
        raise ValueError("inconsistent common evidence")
    return pd.DataFrame(rows)


def inspect_personal_baselines(home, through):
    """Match the original status bytes to their run, never infer version from folder names."""
    lookup = {}
    for path in (home / "shared/runs").glob("*/run_status.json"):
        lookup.setdefault(sha256_file(path), []).append(path)
    entries = []
    for f in sorted(
        (home / "personal-evidence/freeze").glob("strategy_freeze_id=*/strategy_freeze.json")
    ):
        freeze = read(f)
        if pd.Timestamp(freeze["created_at"]).tz_convert("Asia/Shanghai").date() > through:
            continue
        digest = freeze.get("baseline_run_sha256", "")
        paths = lookup.get(digest, [])
        issues = []
        decisions = []
        if len(paths) != 1:
            issues.append("missing_or_ambiguous_run")
        else:
            status = read(paths[0])
            if status.get("status") != "COMPLETE" or status.get("run_id") != paths[0].parent.name:
                issues.append("run_invalid")
            if any(status.get(k) != freeze[k] for k in ["strategy_id", "strategy_version"]):
                issues.append("unbound_status")
            table = paths[0].with_name("decision_table.csv")
            if table.is_file():
                rows = pd.read_csv(table)
                subset = rows.loc[rows.strategy_id == freeze["strategy_id"]]
                decisions = [
                    f"{x.strategy_version}/{x.admission_decision}" for x in subset.itertuples()
                ]
                match = subset.loc[subset.strategy_version == freeze["strategy_version"]]
                if len(match) != 1:
                    issues.append("decision_identity_mismatch")
                elif match.iloc[0].data_status != "PASS":
                    issues.append("data_blocked")
            else:
                issues.append("decision_missing")
        entries.append(
            dict(
                freeze_id=freeze["freeze_id"],
                version=freeze["strategy_version"],
                baseline_sha256=digest,
                decisions=",".join(decisions),
                issues=",".join(issues),
            )
        )
    return pd.DataFrame(entries)
