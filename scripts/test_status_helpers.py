#!/usr/bin/env python3
"""Regression tests for the status → read/reading/to_read/lendable helpers.

Run:  python3 scripts/test_status_helpers.py
(pytest also collects test_status_helpers(); no third-party deps needed.)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from watcher import (  # noqa: E402
    _status_items,
    extract_lendable,
    extract_lent,
    extract_read,
    extract_reading,
    extract_to_read,
)

# (label, frontmatter, read, reading, to_read, lent, lendable)
CASES = [
    # YAML list
    ("list have read", {"status": ["have read"]}, True, False, False, False, True),
    ("list started", {"status": ["started"]}, False, True, False, False, False),
    ("list reading", {"status": ["reading"]}, False, True, False, False, False),
    ("list to read", {"status": ["to read"]}, False, False, True, False, False),
    ("list lent alone", {"status": ["lent"]}, False, False, False, True, False),
    ("list have read + lent", {"status": ["have read", "lent"]}, True, False, False, True, False),
    ("list lent + have read", {"status": ["lent", "have read"]}, True, False, False, True, False),
    ("list to read + lent", {"status": ["to read", "lent"]}, False, False, True, True, False),
    # bare string
    ("bare string reading", {"status": "reading"}, False, True, False, False, False),
    ("bare string have read", {"status": "have read"}, True, False, False, False, True),
    # comma-joined inside one list item
    ("comma-joined item", {"status": ["lent, have read"]}, True, False, False, True, False),
    # case + surrounding whitespace
    ("inline list capitalised", {"status": ["Have Read", "Lent"]}, True, False, False, True, False),
    ("whitespace + case", {"status": ["  HAVE READ  "]}, True, False, False, False, True),
    # empty / missing status
    ("empty list", {"status": []}, False, False, False, False, False),
    ("missing key", {}, False, False, False, False, False),
    ("explicit None", {"status": None}, False, False, False, False, False),
    # substring traps: neither "to read" nor "reading" may set read
    ("substring trap to read", {"status": ["to read"]}, False, False, True, False, False),
    ("substring trap reading", {"status": ["reading"]}, False, True, False, False, False),
    ("substring trap unread", {"status": ["unread"]}, False, False, False, False, False),
]


def _flags(fm):
    return (
        extract_read(fm),
        extract_reading(fm),
        extract_to_read(fm),
        extract_lent(fm),
        extract_lendable(fm),
    )


def test_status_helpers():
    """Every observed frontmatter shape maps to the documented flags."""
    for label, fm, read, reading, to_read, lent, lendable in CASES:
        expected = (read, reading, to_read, lent, lendable)
        got = _flags(fm)
        assert got == expected, f"{label}: expected {expected}, got {got}"


def test_lendable_is_read_and_not_lent():
    """lendable is derived, never independent of read/lent."""
    for fm in (
        {"status": ["have read"]},
        {"status": ["lent"]},
        {"status": ["have read", "lent"]},
        {"status": ["to read"]},
        {},
    ):
        assert extract_lendable(fm) == (extract_read(fm) and not extract_lent(fm))


def test_status_items_normalisation():
    assert _status_items({"status": ["have read", "lent"]}) == ["have read", "lent"]
    assert _status_items({"status": "reading"}) == ["reading"]
    assert _status_items({"status": []}) == []
    assert _status_items({}) == []
    assert _status_items({"status": ["Lent,  Have Read "]}) == ["lent", "have read"]


if __name__ == "__main__":
    failures = 0
    for label, fm, read, reading, to_read, lent, lendable in CASES:
        expected = (read, reading, to_read, lent, lendable)
        got = _flags(fm)
        ok = got == expected
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  {label:28s} " f"read/reading/to_read/lent/lendable = {got}")
        if not ok:
            print(f"      expected {expected}")
    print(f"\n{len(CASES) - failures}/{len(CASES)} cases passed")

    n_items = _status_items({"status": ["Lent,  Have Read "]})
    print(f"_status_items({{'status': ['Lent,  Have Read ']}}) -> {n_items}")

    if failures:
        sys.exit(1)
