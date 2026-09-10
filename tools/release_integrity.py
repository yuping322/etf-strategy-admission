#!/usr/bin/env python3
"""Compute and verify deterministic ETF runtime release hashes."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def release_hash(root: Path) -> str:
    digest = hashlib.sha256()
    files = sorted(
        path
        for path in root.rglob("*")
        if path.is_file()
        and "venv" not in path.relative_to(root).parts
        and path.name != "release_manifest.json"
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    )
    for path in files:
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def verify(root: Path) -> dict[str, object]:
    manifest_path = root / "release_manifest.json"
    if not manifest_path.exists():
        return {"status": "BLOCK", "issues": ["release_manifest_missing"]}
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual = release_hash(root)
    expected = str(raw.get("release_sha256", ""))
    issues = [] if actual == expected else ["release_sha256_mismatch"]
    return {
        "status": "PASS" if not issues else "BLOCK",
        "release_id": raw.get("release_id", ""),
        "expected_sha256": expected,
        "actual_sha256": actual,
        "issues": issues,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["hash", "verify"])
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.command == "hash":
        print(release_hash(args.root.resolve()))
        return
    receipt = verify(args.root.resolve())
    print(json.dumps(receipt, indent=2, sort_keys=True))
    raise SystemExit(0 if receipt["status"] == "PASS" else 1)


if __name__ == "__main__":
    main()
