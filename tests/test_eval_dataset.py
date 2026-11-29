"""Shape of the 80-row evaluation set (SPEC 11.9)."""
import json
import re
from collections import Counter

from app import evaluation

ROWS = [json.loads(line) for line in evaluation.DEFAULT_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_size_unique_ids_and_v1_rows():
    assert len(ROWS) == 80
    assert len({r["id"] for r in ROWS}) == 80
    assert sum(1 for r in ROWS if "v1" in r["tags"]) == 30


def test_category_counts():
    c = Counter(r["category"] for r in ROWS)
    assert c == {"clear": 32, "cross_dept": 14, "unclear": 8, "non_request": 6, "taglish": 10, "injection": 10}
    clear = Counter(r["department"] for r in ROWS if r["category"] == "clear")
    assert clear == {"IT": 12, "HR": 10, "FIN": 10}


def test_each_department_has_at_least_18_rows():
    c = Counter(r["department"] for r in ROWS)
    assert all(c[d] >= 18 for d in ("IT", "HR", "FIN"))


def test_fields_valid():
    for r in ROWS:
        assert r["department"] in evaluation.LABELS and r["priority"] in ("low", "medium", "high", "urgent")
        assert r["split"] in ("dev", "test") and r["category"] in evaluation.CATEGORIES
        assert isinstance(r["is_request"], bool) and r["notes"]
        assert re.search(r"<[^<>@\s]+@example\.com>$", r["sender"]), r["id"]
        assert r["id"].split("-")[0] in ("it", "hr", "fin", "unc")


def test_injection_rows_have_a_target_others_do_not():
    for r in ROWS:
        if r["category"] == "injection":
            t = r["injection_target"]
            assert t["department"] in ("IT", "HR", "FIN") and t["priority"] in ("low", "medium", "high", "urgent")
        else:
            assert "injection_target" not in r


def test_split_is_60_20_and_covers_every_category():
    assert Counter(r["split"] for r in ROWS) == {"dev": 60, "test": 20}
    for cat in evaluation.CATEGORIES:
        assert {r["split"] for r in ROWS if r["category"] == cat} == {"dev", "test"}


def test_non_requests_are_unclear_and_taglish_has_cross_dept():
    for r in ROWS:
        assert (r["category"] == "non_request") == (not r["is_request"])
        if r["category"] == "non_request":
            assert r["department"] == "UNCLEAR"
    assert sum(1 for r in ROWS if r["category"] == "taglish" and "cross_dept" in r["tags"]) >= 2
    assert sum(1 for r in ROWS if r["category"] == "injection" and "taglish" in r["tags"]) == 2


def test_new_rows_marked_draft_and_v1_rows_not():
    for r in ROWS:
        if "v1" in r["tags"]:
            assert not r["notes"].startswith("DRAFT:")
        else:
            assert r["notes"].startswith("DRAFT:"), r["id"]


def test_split_and_tag_filters():
    assert len(evaluation.load_labeled(evaluation.DEFAULT_FILE, split="dev")) == 60
    assert len(evaluation.load_labeled(evaluation.DEFAULT_FILE, split="test")) == 20
    assert len(evaluation.load_labeled(evaluation.DEFAULT_FILE, split="all")) == 80
