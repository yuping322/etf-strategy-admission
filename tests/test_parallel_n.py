import json

import pytest

from tools.parallel_n import BOOK, r, settle


def test_independent_n_book_retry_and_fences(tmp_path):
    root = tmp_path / "new"
    last = "2026-12-28"

    def run(day=last, pin="a", book=BOOK, start=last):
        return settle(root, tmp_path / "work", tmp_path / "bundles", start, day, pin, book)

    with pytest.raises(ValueError, match="wrong N"):
        run(book="other")
    with pytest.raises(FileNotFoundError):
        run(start="")
    state = root / "state"
    state.mkdir(parents=True)
    (state / "data").write_text("1")
    receipt = {
        "day": last,
        "identity": {"book": BOOK, "commit": "a"},
        "files": r.inventory(state),
    }
    (root / "head.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="reset"):
        run(start="")
    with pytest.raises(ValueError, match="wrong receipt"):
        run(pin="b")
    with pytest.raises(ValueError, match="rewind"):
        run(day="2026-12-25")
    assert "未重复" in run()
    (state / "data").write_text("2")
    with pytest.raises(ValueError, match="corrupt"):
        run()
