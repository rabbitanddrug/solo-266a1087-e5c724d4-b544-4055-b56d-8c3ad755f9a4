"""Tests for quarterly enterprise rosters and financial-review classification."""

from __future__ import annotations

import itertools

import pytest

from app import suppression

# A 2x2 quarter whose detail is easy to roster: 1+2+3+4 = 10 households.
DISTRICTS = ["东城区", "西城区"]
INDUSTRIES = ["制造业", "建筑业"]
VALUES = [[1, 2], [3, 4]]
ROW_TOTALS = [sum(row) for row in VALUES]
COL_TOTALS = [sum(VALUES[i][j] for i in range(2)) for j in range(2)]


def register(client, quarter):
    body = {
        "districts": [{"name": n, "total": t}
                      for n, t in zip(DISTRICTS, ROW_TOTALS)],
        "industries": [{"name": n, "total": t}
                       for n, t in zip(INDUSTRIES, COL_TOTALS)],
    }
    response = client.put(f"/api/v1/editor/quarters/{quarter}/totals", json=body)
    assert response.status_code == 200, response.text


def submit_detail(client, quarter, values=VALUES):
    response = client.post(f"/api/v1/editor/quarters/{quarter}/detail",
                           json={"values": values})
    assert response.status_code == 200, response.text
    return response.json()["detail_version"]


def roster_entries(prefix: str, values=VALUES, start: int = 1):
    """One entry per household, in cell order."""
    entries = []
    counter = start - 1
    for i, row in enumerate(values):
        for j, count in enumerate(row):
            for _ in range(count):
                counter += 1
                entries.append({
                    "enterprise_no": f"{prefix}{counter}",
                    "district": DISTRICTS[i],
                    "industry": INDUSTRIES[j],
                })
    return entries


def roster_from_groups(groups):
    """Build a roster from ``(district, industry, [numbers])`` groups."""
    entries = []
    for district, industry, numbers in groups:
        for number in numbers:
            entries.append({"enterprise_no": number, "district": district,
                            "industry": industry})
    return entries


# The same margins as VALUES but a different cell layout: (0,0)=2, (0,1)=1,
# (1,0)=2, (1,1)=5.  A roster must follow the layout, not just the margins.
ALT_VALUES = [[2, 1], [2, 5]]


def submit_roster(client, quarter, version, entries):
    return client.put(f"/api/v1/editor/quarters/{quarter}/roster",
                      json={"detail_version": version, "entries": entries})


def publish_quarter(client, quarter):
    advice = client.post(
        f"/api/v1/editor/quarters/{quarter}/suppression-advice", json={}
    ).json()
    cells = [(c["row"], c["col"]) for c in advice["masked"]]
    assert client.put(f"/api/v1/editor/quarters/{quarter}/mask",
                      json={"cells": cells}).status_code == 200
    response = client.post(f"/api/v1/editor/quarters/{quarter}/publish", json={})
    assert response.status_code == 200, response.text
    return response.json()


# ------------------------------------------------------------------ submission

def test_roster_must_match_detail_cell_by_cell(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    bad = roster_entries("E")
    # Move one enterprise from (1,1) to (0,1): rows/columns still add up, the
    # individual cells do not.
    bad[-1]["district"] = DISTRICTS[0]
    response = submit_roster(client, "2024Q1", version, bad)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "roster_totals_mismatch"
    mismatched = {(cell["row"], cell["col"]) for cell in error["details"]["cells"]}
    assert mismatched == {(0, 1), (1, 1)}


def test_roster_rejects_duplicate_enterprise_numbers(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    entries = roster_entries("E")
    entries[1]["enterprise_no"] = entries[0]["enterprise_no"]
    response = submit_roster(client, "2024Q1", version, entries)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "roster_duplicate_enterprise"
    assert error["details"]["duplicates"][0]["enterprise_no"] == "E1"


def test_roster_rejects_unknown_district_or_industry(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    entries = roster_entries("E")
    entries[0]["district"] = "不存在区"
    response = submit_roster(client, "2024Q1", version, entries)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "roster_unknown_label"
    assert error["details"]["districts"][0]["district"] == "不存在区"


def test_roster_requires_a_detail_version_and_matches_current_one(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    entries = roster_entries("E")

    response = client.put("/api/v1/editor/quarters/2024Q1/roster",
                          json={"entries": entries})
    assert response.status_code == 422

    response = submit_roster(client, "2024Q1", version + 1, entries)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stale_detail_version"


def test_failed_roster_keeps_previous_roster(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    entries = roster_entries("E")
    first = submit_roster(client, "2024Q1", version, entries)
    assert first.status_code == 200
    roster_id = first.json()["roster"]["roster_id"]

    broken = roster_entries("X")
    broken[-1]["district"] = DISTRICTS[0]
    assert submit_roster(client, "2024Q1", version, broken).status_code == 422

    state = client.get("/api/v1/editor/quarters/2024Q1/roster").json()
    assert state["draft"]["roster_id"] == roster_id
    assert state["draft"]["entry_count"] == 10


def test_roster_can_be_replaced_before_publish(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    first = submit_roster(client, "2024Q1", version, roster_entries("A"))
    assert first.status_code == 200
    second = submit_roster(client, "2024Q1", version, roster_entries("B"))
    assert second.status_code == 200
    body = second.json()
    assert body["replaced_roster_id"] == first.json()["roster_id"]
    assert body["roster"]["entry_count"] == 10

    state = client.get("/api/v1/editor/quarters/2024Q1/roster").json()
    assert state["draft"]["roster_id"] == body["roster_id"]


def test_roster_for_older_detail_is_rejected_after_detail_changes(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    assert submit_roster(client, "2024Q1", version, roster_entries("A")).status_code == 200

    new_version = submit_detail(client, "2024Q1", ALT_VALUES)
    assert new_version == version + 1

    response = submit_roster(client, "2024Q1", version, roster_entries("A"))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stale_detail_version"


# -------------------------------------------------------------------- sealing

def test_publish_seals_matching_roster(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    saved = submit_roster(client, "2024Q1", version, roster_entries("E")).json()
    published = publish_quarter(client, "2024Q1")
    assert published["roster_status"] == "sealed"
    assert published["roster"]["roster_id"] == saved["roster_id"]
    assert published["roster"]["detail_version"] == version
    assert published["roster"]["status"] == "sealed"

    state = client.get("/api/v1/editor/quarters/2024Q1/roster").json()
    assert state["draft"] is None
    assert state["sealed"]["roster_id"] == saved["roster_id"]


def test_publish_without_roster_succeeds_and_reports_gap(client):
    register(client, "2024Q1")
    submit_detail(client, "2024Q1")
    published = publish_quarter(client, "2024Q1")
    assert published["roster_status"] == "missing"
    assert published["roster"] is None
    assert published["backfill_available"] is True
    assert published["published_detail_version"] == 1
    # The bulletin itself is readable as usual.
    assert client.get("/api/v1/bulletins/2024Q1").status_code == 200


def test_roster_for_stale_detail_is_not_sealed_at_publish(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    submit_roster(client, "2024Q1", version, roster_entries("A"))

    submit_detail(client, "2024Q1", ALT_VALUES)

    published = publish_quarter(client, "2024Q1")
    assert published["roster_status"] == "missing"
    assert published["roster"] is None
    state = client.get("/api/v1/editor/quarters/2024Q1/roster").json()
    assert state["sealed"] is None
    assert state["draft"] is None


def test_detail_change_and_publish_during_review_period(client):
    """Editors may keep editing the detail/mask; a saved roster is simply
    re-validated against the then-current detail."""
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    submit_roster(client, "2024Q1", version, roster_entries("A"))

    new_version = submit_detail(client, "2024Q1", ALT_VALUES)
    # The replacement roster is accepted for the new version.
    entries = roster_from_groups([
        (DISTRICTS[0], INDUSTRIES[0], ["A1", "A2"]),
        (DISTRICTS[0], INDUSTRIES[1], ["A3"]),
        (DISTRICTS[1], INDUSTRIES[0], ["A4", "A5"]),
        (DISTRICTS[1], INDUSTRIES[1], ["A6", "A7", "A8", "A9", "A10"]),
    ])
    response = submit_roster(client, "2024Q1", new_version, entries)
    assert response.status_code == 200, response.text
    published = publish_quarter(client, "2024Q1")
    assert published["roster_status"] == "sealed"


# ------------------------------------------------------------------- backfill

def test_backfill_once_after_publication(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    publish_quarter(client, "2024Q1")

    entries = roster_entries("E")
    response = submit_roster(client, "2024Q1", version, entries)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backfilled"] is True
    assert body["roster"]["status"] == "sealed"

    # Exactly once: a second backfill is refused and the sealed roster stays.
    again = submit_roster(client, "2024Q1", version, entries)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "roster_already_sealed"
    state = client.get("/api/v1/editor/quarters/2024Q1/roster").json()
    assert state["sealed"]["roster_id"] == body["roster_id"]


def test_backfill_must_use_published_detail_version(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    publish_quarter(client, "2024Q1")
    response = submit_roster(client, "2024Q1", version + 5, roster_entries("E"))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "roster_backfill_version_mismatch"


def test_sealed_roster_cannot_be_replaced(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    submit_roster(client, "2024Q1", version, roster_entries("A"))
    publish_quarter(client, "2024Q1")
    response = submit_roster(client, "2024Q1", version, roster_entries("B"))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "roster_already_sealed"


# --------------------------------------------------------------------- review

def test_review_requires_published_quarter(client):
    register(client, "2024Q1")
    submit_detail(client, "2024Q1")
    response = client.get("/api/v1/editor/review/2024Q1")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "quarter_not_published"


def test_review_reports_only_missing_roster_for_this_quarter(client):
    register(client, "2024Q1")
    submit_detail(client, "2024Q1")
    publish_quarter(client, "2024Q1")
    body = client.get("/api/v1/editor/review/2024Q1").json()
    assert body["status"] == "missing_roster"
    assert body["available"] is False
    assert body["missing_quarters"] == ["2024Q1"]
    assert body["enterprises"] == []


def _published_quarter_with_roster(client, quarter, prefix):
    register(client, quarter)
    version = submit_detail(client, quarter)
    entries = roster_entries(prefix)
    assert submit_roster(client, quarter, version, entries).status_code == 200
    publish_quarter(client, quarter)
    return entries


def test_review_classifies_first_and_repeat_enterprises(client):
    q1 = _published_quarter_with_roster(client, "2024Q1", "E")
    # Q2 reuses half of Q1's enterprises and adds fresh ones.
    register(client, "2024Q2")
    version = submit_detail(client, "2024Q2")
    q2_entries = roster_from_groups([
        (DISTRICTS[0], INDUSTRIES[0], ["E1"]),
        (DISTRICTS[0], INDUSTRIES[1], ["E2", "E3"]),
        (DISTRICTS[1], INDUSTRIES[0], ["N4", "N5", "N6"]),
        (DISTRICTS[1], INDUSTRIES[1], ["N7", "N8", "N9", "N10"]),
    ])
    assert submit_roster(client, "2024Q2", version, q2_entries).status_code == 200
    publish_quarter(client, "2024Q2")

    body = client.get("/api/v1/editor/review/2024Q2").json()
    assert body["status"] == "ok"
    assert body["missing_quarters"] == []
    by_number = {row["enterprise_no"]: row for row in body["enterprises"]}
    repeats = [entry for entry in q2_entries
               if entry["enterprise_no"] in {e["enterprise_no"] for e in q1}]
    assert len(repeats) == 3
    for entry in repeats:
        row = by_number[entry["enterprise_no"]]
        assert row["classification"] == "repeat"
        assert row["classification_label"] == "再次受助"
        assert row["seen_in"] == ["2024Q1"]
    for entry in q2_entries:
        if entry in repeats:
            continue
        row = by_number[entry["enterprise_no"]]
        assert row["classification"] == "first"
        assert row["classification_label"] == "首次受助"
        assert row["seen_in"] == []


def test_review_pending_when_a_prior_quarter_has_no_roster(client):
    register(client, "2024Q1")
    submit_detail(client, "2024Q1")
    publish_quarter(client, "2024Q1")          # no roster in Q1

    _published_quarter_with_roster(client, "2024Q2", "E")

    body = client.get("/api/v1/editor/review/2024Q2").json()
    assert body["missing_quarters"] == ["2024Q1"]
    assert body["enterprises"]
    for row in body["enterprises"]:
        assert row["classification"] == "pending"
        assert row["classification_label"] == "待核"
        assert row["missing_quarters"] == ["2024Q1"]


def test_review_backfill_of_prior_quarter_applies_to_later_queries(client):
    register(client, "2024Q1")
    q1_version = submit_detail(client, "2024Q1")
    publish_quarter(client, "2024Q1")          # no roster in Q1

    q2_entries = _published_quarter_with_roster(client, "2024Q2", "E")

    before = client.get("/api/v1/editor/review/2024Q2").json()
    assert before["missing_quarters"] == ["2024Q1"]
    assert all(row["classification"] == "pending"
               for row in before["enterprises"])

    # Backfill Q1 with exactly the same enterprises: they were relieved in Q1,
    # so the Q2 query must now call them repeats.
    assert submit_roster(client, "2024Q1", q1_version,
                         q2_entries).status_code == 200
    after = client.get("/api/v1/editor/review/2024Q2").json()
    assert after["missing_quarters"] == []
    assert after["enterprises"]
    for row in after["enterprises"]:
        assert row["classification"] == "repeat"
        assert row["seen_in"] == ["2024Q1"]


def test_review_is_scoped_to_the_calendar_year(client):
    _published_quarter_with_roster(client, "2023Q4", "OLD")
    q1_entries = _published_quarter_with_roster(client, "2024Q1", "E")
    # An enterprise seen only in 2023 is newly relieved in 2024Q1.
    body = client.get("/api/v1/editor/review/2024Q1").json()
    assert body["year"] == "2024"
    assert body["prior_quarters"] == []
    for row in body["enterprises"]:
        assert row["classification"] == "first"


def test_review_filters_and_lists_enterprise_details(client):
    _published_quarter_with_roster(client, "2024Q1", "E")
    register(client, "2024Q2")
    version = submit_detail(client, "2024Q2")
    q2_entries = roster_from_groups([
        (DISTRICTS[0], INDUSTRIES[0], ["E1"]),
        (DISTRICTS[0], INDUSTRIES[1], ["E2", "E3"]),
        (DISTRICTS[1], INDUSTRIES[0], ["N4", "N5", "N6"]),
        (DISTRICTS[1], INDUSTRIES[1], ["N7", "N8", "N9", "N10"]),
    ])
    submit_roster(client, "2024Q2", version, q2_entries)
    publish_quarter(client, "2024Q2")

    body = client.get("/api/v1/editor/review/2024Q2",
                      params=[("enterprise_no", "E1"),
                              ("enterprise_no", "N4")]).json()
    assert {row["enterprise_no"] for row in body["enterprises"]} == {"E1", "N4"}

    body = client.get("/api/v1/editor/review/2024Q2",
                      params={"district": DISTRICTS[0]}).json()
    assert all(row["district"] == DISTRICTS[0] for row in body["enterprises"])

    post = client.post("/api/v1/editor/review/2024Q2",
                       json={"enterprise_nos": ["E1", "N4"]}).json()
    assert {row["enterprise_no"] for row in post["enterprises"]} == {"E1", "N4"}


def test_review_uses_only_sealed_rosters(client):
    register(client, "2024Q1")
    q1_version = submit_detail(client, "2024Q1")
    publish_quarter(client, "2024Q1")

    _published_quarter_with_roster(client, "2024Q2", "E")

    # A Q1 roster saved *before* Q1 was published would have been sealed; here
    # Q1 is published without any roster, and a draft cannot be injected after
    # the fact except through the single allowed backfill.
    body = client.get("/api/v1/editor/review/2024Q2").json()
    assert body["missing_quarters"] == ["2024Q1"]
    assert submit_roster(client, "2024Q1", q1_version,
                         roster_entries("E")).status_code == 200
    # The backfilled roster is sealed by definition, so it now counts.
    body = client.get("/api/v1/editor/review/2024Q2").json()
    assert body["missing_quarters"] == []


def test_roster_endpoints_require_editor_token(client):
    from fastapi.testclient import TestClient

    anonymous = TestClient(client.app)
    assert anonymous.get("/api/v1/editor/quarters/2024Q1/roster").status_code == 401
    assert anonymous.get("/api/v1/editor/review/2024Q1").status_code == 401


# ------------------------------------------------------------------ atomicity

def test_write_failure_keeps_previous_roster(client, monkeypatch):
    """If the INSERT fails, the transaction rolls back and the old draft stays."""
    import sqlite3

    import app.db as db_module

    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    first = submit_roster(client, "2024Q1", version, roster_entries("A"))
    assert first.status_code == 200
    original_id = first.json()["roster"]["roster_id"]

    real_connect = db_module.connect
    failures = {"n": 0}

    class Boom(sqlite3.OperationalError):
        pass

    class FlakyConnection:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO rosters" in sql:
                failures["n"] += 1
                raise Boom("disk I/O error while writing roster")
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    def flaky_connect(path):
        return FlakyConnection(real_connect(path))

    monkeypatch.setattr(db_module, "connect", flaky_connect)
    try:
        with pytest.raises(Boom):
            submit_roster(client, "2024Q1", version, roster_entries("B"))
    finally:
        monkeypatch.setattr(db_module, "connect", real_connect)

    assert failures["n"] == 1
    state = client.get("/api/v1/editor/quarters/2024Q1/roster").json()
    assert state["draft"]["roster_id"] == original_id
    assert state["draft"]["entry_count"] == 10


def test_conflict_keeps_previous_roster(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    original = submit_roster(client, "2024Q1", version, roster_entries("A")).json()

    submit_detail(client, "2024Q1", ALT_VALUES)      # version 2

    conflicted = submit_roster(client, "2024Q1", version, roster_entries("A"))
    assert conflicted.status_code == 409
    state = client.get("/api/v1/editor/quarters/2024Q1/roster").json()
    assert state["draft"]["roster_id"] == original["roster_id"]
    assert state["draft_matches_current_detail"] is False


def test_roster_accepts_integer_enterprise_numbers_and_aliases(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    entries = []
    index = 0
    for i, row in enumerate(VALUES):
        for j, count in enumerate(row):
            for _ in range(count):
                index += 1
                entries.append({
                    "企业号": index,          # integer + Chinese alias
                    "区县": DISTRICTS[i],
                    "行业": INDUSTRIES[j],
                })
    response = submit_roster(client, "2024Q1", version, entries)
    assert response.status_code == 200, response.text
    state = client.get("/api/v1/editor/quarters/2024Q1/roster/entries",
                       params={"include_entries": True}).json()
    assert [e["enterprise_no"] for e in state["entries"]] == [
        str(i) for i in range(1, 11)
    ]


def test_roster_entries_endpoint_returns_saved_rows(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    submit_roster(client, "2024Q1", version, roster_entries("E"))
    state = client.get("/api/v1/editor/quarters/2024Q1/roster/entries",
                       params={"include_entries": True}).json()
    assert state["status"] == "submitted"
    assert len(state["entries"]) == 10
    assert {"enterprise_no", "district", "industry"} <= set(state["entries"][0])


def test_review_rejects_unknown_quarter(client):
    assert client.get("/api/v1/editor/review/2030Q1").status_code == 404


def test_review_post_and_alias_routes_agree(client):
    _published_quarter_with_roster(client, "2024Q1", "E")
    first = client.get("/api/v1/editor/review/2024Q1").json()
    alias = client.get("/api/v1/editor/quarters/2024Q1/review").json()
    posted = client.post("/api/v1/editor/review/2024Q1", json={}).json()
    assert first == alias == posted


def test_admin_state_exposes_roster_bookkeeping(client):
    register(client, "2024Q1")
    version = submit_detail(client, "2024Q1")
    submit_roster(client, "2024Q1", version, roster_entries("E"))
    state = client.get("/api/v1/editor/quarters/2024Q1").json()
    assert state["roster"]["draft"]["detail_version"] == version
    assert state["roster"]["sealed"] is None
