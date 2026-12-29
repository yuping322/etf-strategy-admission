"""Read-only upstream, rolling content-addressed archive, isolated engineering runner."""

from __future__ import annotations

import argparse
import shutil
import tempfile
import zipfile
from pathlib import Path

import pandas as pd

from etf_strategy_admission.core.hashing import sha256_file

from .coverage import ZONE, read, target
from .evidence import dump, inventory, local_file, require
from .review import review
from .runner import run, verify


def pack(root, transfer):
    transfer.mkdir(exist_ok=True, parents=True)
    index = inventory(root)
    with zipfile.ZipFile(transfer / "objects.zip", "w", zipfile.ZIP_DEFLATED) as z:
        written = set()
        for key, digest in index.items():
            if digest not in written:
                z.write(root / key, digest)
                written.add(digest)
    with tempfile.TemporaryDirectory(dir=transfer) as tmp:
        path = Path(tmp) / "paths.json"
        dump(path, index)
        path.replace(transfer / "paths.json")


def restore(root, transfer):
    require(not root.exists(), "refuse to overwrite a previous observation")
    index = read(transfer / "paths.json")
    require("head.json" in index and "registration.json" not in index, "invalid observation")
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        stage = Path(tmp) / "archive"
        with zipfile.ZipFile(transfer / "objects.zip") as z:
            for key, digest in index.items():
                path = local_file(stage, key)
                path.parent.mkdir(exist_ok=True, parents=True)
                with z.open(digest) as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                require(sha256_file(path) == digest, "archive corrupt")
        history = verify(stage, deep=False)
        require(all(r["mode"] == "engineering" for r in history), "not an observation")
        stage.rename(root)


def observe(work, now):
    archive = work / "observation"
    day = target(now)
    bundle = work / "input/bundles" / f"bundle_date={day}"
    require(not (archive / "registration.json").exists(), "scheduled job is engineering only")
    require(
        bundle.is_dir()
        and not bundle.is_symlink()
        and bundle.resolve().is_relative_to((work / "input").resolve()),
        f"N has not published {day}, previous archive retained",
    )
    run(archive, bundle, day, work / "empty", recover=True)
    out = work / "daily-report"
    out.mkdir()
    review(archive, out, pd.Timestamp.now(tz=ZONE))
    pack(archive, work / "transfer")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("command", choices=["restore", "observe"])
    args = cli.parse_args()
    if args.command == "restore":
        restore(Path("var/observation"), Path("var/transfer"))
    else:
        observe(Path("var"), pd.Timestamp.now(tz=ZONE))
