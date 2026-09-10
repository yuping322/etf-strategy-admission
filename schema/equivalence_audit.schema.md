# `equivalence_audit/2.0`

Automated replacement for the legacy human equivalence approval. It binds the
candidate report hash to the golden strategy and an `ai_audit_id`. `decision`
is `verified` only when the candidate and every automated check pass.
`human_review_required` is always `false` in personal mode.
