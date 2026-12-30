import json
import time
from dataclasses import asdict

import pytest

from auto_improvement.spine.ledger import Ledger, LedgerEntry

GOOD = {"fp": "good", "kind": "bug", "target": "a.py::f", "status": "filed"}

#: What an append cut short by a full disk leaves at the end of the file: part of a
#: record and no newline.
CUT = '{"fp": "cut", "kind": "bug", "target": "c.py::g", "status": "seen", "note": "x'


def _write(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_row_with_non_numeric_ts_does_not_break_known(tmp_path):
    p = tmp_path / "ledger.jsonl"
    _write(p, [dict(GOOD, fp="bad", status="error", ts="yesterday"), GOOD])
    led = Ledger(p)
    assert led.known("bad") is False
    assert led.known("good") is True
    assert led.terminal_targets() == ["a.py::f"]


def test_soft_terminal_row_stamped_far_in_the_future_is_retryable(tmp_path):
    p = tmp_path / "ledger.jsonl"
    _write(p, [dict(GOOD, fp="f", status="error", ts=time.time() + 10**9)])
    assert Ledger(p, retry_cooldown_s=3600).known("f") is False


def test_rows_with_a_non_string_field_are_ignored(tmp_path):
    p = tmp_path / "ledger.jsonl"
    bad = [
        dict(GOOD, fp=["x"]),
        dict(GOOD, fp="k", kind=5),
        dict(GOOD, fp="t1", target=[]),
        dict(GOOD, fp="t2", target=5),
        dict(GOOD, fp="s", status=None),
    ]
    _write(p, bad + [GOOD])
    led = Ledger(p)
    assert led.known("t1") is False
    assert led.known("s") is False
    assert led.known("good") is True
    assert led.terminal_targets() == ["a.py::f"]


@pytest.mark.parametrize(
    "tail, kept",
    [(CUT, []), (json.dumps(dict(GOOD, fp="c", cr="PR-3")), ["PR-3"])],
    ids=["mid-record", "on-the-newline"],
)
def test_a_record_after_a_cut_append_survives_a_reload(tmp_path, tail, kept):
    p = tmp_path / "ledger.jsonl"
    led = Ledger(p)
    led.record(LedgerEntry(**dict(GOOD, fp="a", cr="PR-1")))
    with open(p, "a", encoding="utf-8") as f:
        f.write(tail)
    led.record(LedgerEntry(**dict(GOOD, fp="b", cr="PR-2")))
    reloaded = Ledger(p)
    assert reloaded.status_of("b") == "filed"
    assert reloaded.known("b") is True
    assert sorted(reloaded.filed_crs()) == sorted(["PR-1", "PR-2", *kept])


@pytest.mark.parametrize("existing", [False, True], ids=["no-file", "empty-file"])
def test_records_on_a_clean_ledger_are_appended_one_per_line(tmp_path, existing):
    p = tmp_path / "ledger.jsonl"
    if existing:
        p.write_text("", encoding="utf-8")
    led = Ledger(p)
    rows = [LedgerEntry(**dict(GOOD, fp=fp, ts=1.0)) for fp in ("a", "b")]
    for row in rows:
        led.record(row)
    text = p.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert [json.loads(line) for line in text.split("\n")[:-1]] == [asdict(r) for r in rows]
