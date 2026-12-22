"""L1 compatibility facade re-exporting L0 passport verifier."""

from __future__ import annotations

from ..dependency.passport_verify import PassportVerificationResult, verify_etf_passport

__all__ = ["PassportVerificationResult", "verify_etf_passport"]
