# `ai_audit/1.0`

The personal workflow creates this immutable audit automatically. It records
the judge engine/model id, prompt hash, input evidence hashes, deterministic
checks, hard blocks, confidence, recommendation and a hash-bound
`attestation_sha256`. A model recommendation
cannot override a failed technical check; missing or malformed evidence is a
block. The trial census is accepted only when its explicit matrix has unique
trial IDs, complete immutable run hashes and matching source evidence. The
default engine is `deterministic_evidence_judge_v1`, an auditable local judge;
an external structured model can be injected with `ETF_AI_JUDGE_COMMAND`, but
timeout, malformed output or low confidence always fail closed.
