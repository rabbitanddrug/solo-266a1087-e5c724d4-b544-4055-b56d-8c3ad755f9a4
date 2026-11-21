"""Business rules for registering, masking and publishing a quarter.

Lifecycle of one quarter:

1. ``register_totals`` fixes the district and industry labels and their
   published totals.  This is immutable afterwards (published numbers may not
   be quietly rewritten).
2. ``submit_detail`` stores a new immutable detail version, validating that its
   margins match the registered totals and that no 1-4 household cell is put on
   the must-public list.
3. ``put_mask`` stores the editor's masking for the *current* detail version.
   A mask is bound to a detail version, so editing the detail implicitly
   invalidates the old masking plan (it can never be reused by accident).
4. ``publish`` re-runs the full validation at the moment of publication and
   stores an immutable snapshot.  A failed publish leaves the previous
   bulletin untouched.

Only one bulletin per quarter: the first successful publish wins, everything
afterwards is a 409 conflict.

Rosters ("名册") sit alongside a quarter's detail:

* ``submit_roster`` stores a complete quarterly batch of enterprises, each
  tagged with a district and industry, for one detail version.  The batch must
  aggregate cell-for-cell to that version's detail.  A newer submission simply
  replaces the previous draft (it becomes ``superseded``); nothing is sealed
  before publication.
* ``publish`` seals the roster that matches the detail version actually
  published.  Missing rosters never block publication; they are reported in
  the publish response and can be backfilled exactly once afterwards.
* ``review`` (financial review) classifies an enterprise by comparing the
  quarter's sealed roster with the sealed rosters of earlier quarters in the
  same calendar year.  Only sealed rosters are consulted, and every sealed
  roster is read in the same SQLite snapshot.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from . import suppression
from .db import snapshot, transaction
from .errors import ApiError, conflict, not_found
from .models import (
    DetailSubmission,
    MaskSubmission,
    PublishRequest,
    RosterSubmission,
    TotalsRegistration,
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cells(raw: Iterable[Any]) -> set[tuple[int, int]]:
    """Normalise cell references (pairs or ``{row, col}`` objects)."""
    out: set[tuple[int, int]] = set()
    for item in raw:
        if isinstance(item, (list, tuple)):
            r, c = item
        else:
            r, c = item.row, item.col
        out.add((int(r), int(c)))
    return out


def validate_dimensions(values: Sequence[Sequence[int]], n_rows: int,
                        n_cols: int) -> None:
    if len(values) != n_rows:
        raise ApiError(422, "dimension_mismatch",
                       f"detail has {len(values)} rows but {n_rows} districts "
                       f"were published", {"expected_rows": n_rows,
                                           "got_rows": len(values)})
    for index, row in enumerate(values):
        if len(row) != n_cols:
            raise ApiError(422, "dimension_mismatch",
                           f"detail row {index} has {len(row)} columns but "
                           f"{n_cols} industries were published",
                           {"row": index, "expected_cols": n_cols,
                            "got_cols": len(row)})


def validate_totals(values: Sequence[Sequence[int]], row_totals: Sequence[int],
                    col_totals: Sequence[int]) -> list[dict]:
    """Return every margin mismatch, identifying the offending row/column."""
    issues: list[dict] = []
    for i, (row, expected) in enumerate(zip(values, row_totals)):
        actual = sum(row)
        if actual != expected:
            issues.append({"axis": "row", "index": i, "expected": expected,
                           "actual": actual, "delta": actual - expected})
    for j, expected in enumerate(col_totals):
        actual = sum(values[i][j] for i in range(len(values)))
        if actual != expected:
            issues.append({"axis": "column", "index": j, "expected": expected,
                           "actual": actual, "delta": actual - expected})
    return issues


def totals_mismatch(issues: list[dict]) -> ApiError:
    bad_rows = [i["index"] for i in issues if i["axis"] == "row"]
    bad_cols = [i["index"] for i in issues if i["axis"] == "column"]
    parts = []
    if bad_rows:
        parts.append("rows " + ", ".join(str(i) for i in bad_rows))
    if bad_cols:
        parts.append("columns " + ", ".join(str(i) for i in bad_cols))
    return ApiError(
        422, "totals_mismatch",
        "detail does not add up to the published totals: " + "; ".join(parts),
        {"rows": bad_rows, "columns": bad_cols, "mismatches": issues,
         "note": "the previous valid detail version is kept unchanged"},
    )


class BulletinService:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    # ------------------------------------------------------------------ setup

    def ensure_editor_token(self) -> str | None:
        """Create a bootstrap token on an empty database and return it once."""
        from .db import connect

        conn = connect(self.db_path)
        try:
            with transaction(conn):
                # Only a completely empty token table triggers the bootstrap,
                # so revoking every token cannot silently mint a new one.
                count = conn.execute(
                    "SELECT COUNT(*) FROM editor_tokens"
                ).fetchone()[0]
                if count:
                    return None
                token = "ed_" + secrets.token_urlsafe(32)
                conn.execute(
                    "INSERT INTO editor_tokens(label, token_hash, created_at) "
                    "VALUES(?,?,?)",
                    ("bootstrap", hash_token(token), now()),
                )
                return token
        finally:
            conn.close()

    def create_token(self, label: str) -> tuple[int, str]:
        from .db import connect

        token = "ed_" + secrets.token_urlsafe(32)
        conn = connect(self.db_path)
        try:
            cur = conn.execute(
                "INSERT INTO editor_tokens(label, token_hash, created_at) "
                "VALUES(?,?,?)",
                (label, hash_token(token), now()),
            )
            return int(cur.lastrowid), token
        finally:
            conn.close()

    def token_is_valid(self, token: str | None) -> bool:
        from .db import connect

        if not token:
            return False
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM editor_tokens WHERE token_hash=? AND revoked_at IS NULL",
                (hash_token(token),),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    # -------------------------------------------------------------- utilities

    def _quarter_row(self, conn, quarter: str):
        row = conn.execute("SELECT * FROM quarters WHERE quarter=?",
                           (quarter,)).fetchone()
        if row is None:
            raise not_found("quarter", quarter)
        return row

    @staticmethod
    def _detail_row(conn, quarter: str, version: int):
        return conn.execute(
            "SELECT * FROM detail_versions WHERE quarter=? AND version=?",
            (quarter, version),
        ).fetchone()

    @staticmethod
    def _latest_detail(conn, quarter: str):
        return conn.execute(
            "SELECT * FROM detail_versions WHERE quarter=? "
            "ORDER BY version DESC LIMIT 1",
            (quarter,),
        ).fetchone()

    @staticmethod
    def _bulletin_row(conn, quarter: str):
        return conn.execute("SELECT * FROM bulletins WHERE quarter=?",
                            (quarter,)).fetchone()

    @staticmethod
    def _roster_live(conn, quarter: str):
        """The unsealed submission currently on file, if any."""
        return conn.execute(
            "SELECT * FROM rosters WHERE quarter=? AND status='submitted'",
            (quarter,),
        ).fetchone()

    @staticmethod
    def _roster_sealed(conn, quarter: str):
        return conn.execute(
            "SELECT * FROM rosters WHERE quarter=? AND status='sealed'",
            (quarter,),
        ).fetchone()

    @staticmethod
    def _roster_row(conn, quarter: str, roster_id: int):
        return conn.execute(
            "SELECT * FROM rosters WHERE quarter=? AND id=?",
            (quarter, roster_id),
        ).fetchone()

    @staticmethod
    def _roster_summary(row) -> dict[str, Any]:
        return {
            "roster_id": row["id"],
            "quarter": row["quarter"],
            "detail_version": row["detail_version"],
            "entry_count": row["entry_count"],
            "status": row["status"],
            "submitted_at": row["created_at"],
            "sealed_at": row["sealed_at"],
        }

    @staticmethod
    def _mask_row(conn, quarter: str, detail_version: int):
        return conn.execute(
            "SELECT * FROM mask_plans WHERE quarter=? AND detail_version=?",
            (quarter, detail_version),
        ).fetchone()

    @staticmethod
    def _cell_list(cells) -> list[dict]:
        return [{"row": r, "col": c} for r, c in sorted(cells)]

    # -------------------------------------------------------------- register

    def register_totals(self, quarter: str, body: TotalsRegistration,
                        token_id: int | None) -> dict[str, Any]:
        from .db import connect

        districts = body.districts
        industries = body.industries
        row_totals = [d.total for d in districts]
        col_totals = [i.total for i in industries]
        if sum(row_totals) != sum(col_totals):
            raise ApiError(
                422,
                "totals_inconsistent",
                "the sum of district totals differs from the sum of industry "
                "totals",
                {
                    "district_sum": sum(row_totals),
                    "industry_sum": sum(col_totals),
                    "delta": sum(row_totals) - sum(col_totals),
                },
            )

        registered_at = now()
        conn = connect(self.db_path)
        try:
            with transaction(conn):
                existing = conn.execute(
                    "SELECT quarter FROM quarters WHERE quarter=?", (quarter,)
                ).fetchone()
                if existing is not None:
                    raise conflict(
                        "totals_already_registered",
                        f"totals for {quarter} are already registered and fixed",
                        {"quarter": quarter},
                    )
                conn.execute(
                    "INSERT INTO quarters(quarter, district_labels, "
                    "industry_labels, row_totals, col_totals, registered_at, "
                    "registered_by) VALUES(?,?,?,?,?,?,?)",
                    (
                        quarter,
                        json.dumps([d.name for d in districts]),
                        json.dumps([i.name for i in industries]),
                        json.dumps(row_totals),
                        json.dumps(col_totals),
                        registered_at,
                        token_id,
                    ),
                )
        finally:
            conn.close()

        try:
            bulletin = self.get_public(quarter)
        except ApiError:
            bulletin = None
        return {
            "quarter": quarter,
            "districts": [d.name for d in districts],
            "industries": [i.name for i in industries],
            "row_totals": row_totals,
            "col_totals": col_totals,
            "grand_total": sum(row_totals),
            "registered_at": registered_at,
            "bulletin": bulletin,
            "note": "published totals are now fixed for this quarter",
        }

    # ----------------------------------------------------------------- detail

    def submit_detail(self, quarter: str, body: DetailSubmission,
                      token_id: int | None) -> dict[str, Any]:
        from .db import connect

        conn = connect(self.db_path)
        try:
            with transaction(conn):
                q = self._quarter_row(conn, quarter)
                row_totals = json.loads(q["row_totals"])
                col_totals = json.loads(q["col_totals"])
                validate_dimensions(body.values, len(row_totals), len(col_totals))

                mismatches = validate_totals(body.values, row_totals, col_totals)
                if mismatches:
                    raise totals_mismatch(mismatches)

                latest = self._latest_detail(conn, quarter)
                current_version = latest["version"] if latest else 0
                if body.expected_version is not None and \
                        body.expected_version != current_version:
                    raise conflict(
                        "stale_detail_version",
                        "detail was modified by someone else; reload and retry",
                        {"expected_version": body.expected_version,
                         "current_version": current_version,
                         "latest_valid_detail_version": current_version},
                    )

                public = _cells(body.must_public)
                n_rows, n_cols = len(row_totals), len(col_totals)
                for r, c in public:
                    if not (0 <= r < n_rows and 0 <= c < n_cols):
                        raise ApiError(422, "cell_out_of_range",
                                       f"must_public cell ({r},{c}) is outside "
                                       f"the {n_rows}x{n_cols} table",
                                       {"row": r, "col": c})
                sensitive_public = sorted(
                    (r, c) for r, c in public if 1 <= body.values[r][c] <= 4
                )
                if sensitive_public:
                    raise conflict(
                        "sensitive_cell_must_be_masked",
                        "cells with 1-4 households cannot be required public",
                        {"cells": self._cell_list(sensitive_public)},
                    )

                new_version = current_version + 1
                conn.execute(
                    "INSERT INTO detail_versions(quarter, version, values_json, "
                    "must_public, created_at, created_by) VALUES(?,?,?,?,?,?)",
                    (
                        quarter,
                        new_version,
                        json.dumps(body.values),
                        json.dumps(sorted([r, c] for r, c in public)),
                        now(),
                        token_id,
                    ),
                )
                # The mask is bound to its detail version, so the previous
                # plan is now superseded and can never be published again. It
                # is kept so the rejection can name it explicitly.
                previous_mask = (self._mask_row(conn, quarter, current_version)
                                 if current_version else None)
        finally:
            conn.close()

        state = self.get_admin_state(quarter)
        state["detail_version"] = new_version
        state["invalidated_mask_version"] = (
            previous_mask["mask_version"] if previous_mask is not None else None
        )
        return state

    # ----------------------------------------------------------------- roster

    @staticmethod
    def _roster_cells(entries: list[dict], district_index: dict[str, int],
                      industry_index: dict[str, int]) -> dict[tuple[int, int],
                                                                 int]:
        counts: dict[tuple[int, int], int] = {}
        for entry in entries:
            key = (district_index[entry["district"]],
                   industry_index[entry["industry"]])
            counts[key] = counts.get(key, 0) + 1
        return counts

    def _validate_roster(self, quarter_row, detail,
                         body: RosterSubmission):
        """Check uniqueness, labels, and cell-for-cell agreement with detail.

        Returns the normalised entries.  Every check is done against the
        detail version named in the submission -- never against the latest
        version -- so a stale submission fails loudly instead of being
        silently re-interpreted.
        """
        districts = json.loads(quarter_row["district_labels"])
        industries = json.loads(quarter_row["industry_labels"])
        district_index = {name: i for i, name in enumerate(districts)}
        industry_index = {name: i for i, name in enumerate(industries)}

        entries: list[dict] = []
        seen: dict[str, int] = {}
        duplicates: list[dict] = []
        unknown_districts: list[dict] = []
        unknown_industries: list[dict] = []
        for position, entry in enumerate(body.entries):
            number = entry.enterprise_no
            if number in seen:
                duplicates.append({"enterprise_no": number,
                                   "first_row": seen[number],
                                   "row": position})
            else:
                seen[number] = position
            if entry.district not in district_index:
                unknown_districts.append({"row": position,
                                          "district": entry.district})
            if entry.industry not in industry_index:
                unknown_industries.append({"row": position,
                                           "industry": entry.industry})
            entries.append({
                "enterprise_no": number,
                "district": entry.district,
                "industry": entry.industry,
            })

        if duplicates:
            raise ApiError(
                422, "roster_duplicate_enterprise",
                "an enterprise number may appear only once per quarter",
                {"duplicates": duplicates,
                 "note": "the previous roster (if any) is kept unchanged"},
            )
        if unknown_districts or unknown_industries:
            raise ApiError(
                422, "roster_unknown_label",
                "every roster row must use a district and an industry "
                "registered for the quarter",
                {"districts": unknown_districts,
                 "industries": unknown_industries,
                 "known_districts": districts,
                 "known_industries": industries,
                 "note": "the previous roster (if any) is kept unchanged"},
            )

        values = json.loads(detail["values_json"])
        expected: dict[tuple[int, int], int] = {}
        for i, row in enumerate(values):
            for j, value in enumerate(row):
                if value:
                    expected[(i, j)] = value
        actual = self._roster_cells(entries, district_index, industry_index)
        mismatches = []
        for key in sorted(set(expected) | set(actual)):
            want, got = expected.get(key, 0), actual.get(key, 0)
            if want != got:
                mismatches.append({
                    "district": districts[key[0]],
                    "industry": industries[key[1]],
                    "row": key[0],
                    "col": key[1],
                    "detail": want,
                    "roster": got,
                    "delta": got - want,
                })
        if mismatches:
            raise ApiError(
                422, "roster_totals_mismatch",
                "the roster does not reproduce the detail cell by cell",
                {"detail_version": detail["version"],
                 "detail_total": sum(expected.values()),
                 "roster_total": sum(actual.values()),
                 "cells": mismatches,
                 "note": "the previous roster (if any) is kept unchanged"},
            )
        return entries

    def get_roster(self, quarter: str) -> dict[str, Any]:
        """Editor view of the current draft, the sealed roster, or both."""
        from .db import connect

        conn = connect(self.db_path)
        try:
            self._quarter_row(conn, quarter)
            live = self._roster_live(conn, quarter)
            sealed = self._roster_sealed(conn, quarter)
            bulletin = self._bulletin_row(conn, quarter)
            latest = self._latest_detail(conn, quarter)
        finally:
            conn.close()
        current_detail_version = latest["version"] if latest else None
        return {
            "quarter": quarter,
            "draft": self._roster_summary(live) if live else None,
            "sealed": self._roster_summary(sealed) if sealed else None,
            "current_detail_version": current_detail_version,
            # A saved draft that no longer matches the current detail version
            # cannot be sealed at publish time; the editor must replace it.
            "draft_matches_current_detail": bool(
                live is not None and
                live["detail_version"] == current_detail_version
            ),
            "published": bulletin is not None,
            "bulletin_detail_version": (
                bulletin["detail_version"] if bulletin else None
            ),
            "backfill_available": bool(
                bulletin is not None and sealed is None
            ),
        }

    def submit_roster(self, quarter: str, body: RosterSubmission,
                      token_id: int | None) -> dict[str, Any]:
        """Store (or replace) the roster for ``body.detail_version``.

        Validation against the *then current* detail and publication state
        happens inside the same write transaction as the insert.  A conflict
        or a failed write rolls the transaction back, so the previous roster
        remains exactly as it was.
        """
        from .db import connect

        conn = connect(self.db_path)
        try:
            with transaction(conn):
                q = self._quarter_row(conn, quarter)
                bulletin = self._bulletin_row(conn, quarter)
                sealed = self._roster_sealed(conn, quarter)
                if sealed is not None:
                    raise conflict(
                        "roster_already_sealed",
                        "this quarter already has a sealed roster; it can no "
                        "longer be replaced",
                        {"quarter": quarter,
                         "roster_id": sealed["id"],
                         "detail_version": sealed["detail_version"]},
                    )

                if bulletin is not None:
                    # Post-publication backfill: exactly one roster, and only
                    # for the detail version the bulletin actually used.
                    published_version = bulletin["detail_version"]
                    if body.detail_version != published_version:
                        raise conflict(
                            "roster_backfill_version_mismatch",
                            "a missing roster can only be backfilled for the "
                            "detail version the bulletin published",
                            {"quarter": quarter,
                             "published_detail_version": published_version,
                             "submitted_for": body.detail_version},
                        )
                    submitted_version = published_version
                    detail = self._detail_row(conn, quarter,
                                              published_version)
                else:
                    latest = self._latest_detail(conn, quarter)
                    if latest is None:
                        raise ApiError(409, "detail_required",
                                       "submit a detail version before a "
                                       "roster")
                    if body.detail_version != latest["version"]:
                        raise conflict(
                            "stale_detail_version",
                            "a roster may only be submitted for the current "
                            "detail version",
                            {"submitted_for": body.detail_version,
                             "current_detail_version": latest["version"]},
                        )
                    submitted_version = latest["version"]
                    detail = latest

                if detail is None:
                    raise conflict(
                        "detail_version_not_found",
                        "the detail version named by the roster does not exist",
                        {"quarter": quarter,
                         "detail_version": submitted_version},
                    )
                entries = self._validate_roster(q, detail, body)

                created_at = now()
                previous = self._roster_live(conn, quarter)
                previous_id = previous["id"] if previous else None
                # Retire the previous draft and insert the replacement in the
                # same transaction.  Either both happen or neither does; a
                # failure rolls back and leaves the old roster exactly as it
                # was.  (After publication there is no live draft; the backfill
                # insert below is the only roster write left.)
                published = bulletin is not None
                conn.execute(
                    "UPDATE rosters SET status='superseded' "
                    "WHERE quarter=? AND status='submitted'",
                    (quarter,),
                )
                cur = conn.execute(
                    "INSERT INTO rosters(quarter, detail_version, entries_json, "
                    "entry_count, status, created_at, created_by) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        quarter,
                        submitted_version,
                        json.dumps(entries, ensure_ascii=False),
                        len(entries),
                        "sealed" if published else "submitted",
                        created_at,
                        token_id,
                    ),
                )
                roster_id = int(cur.lastrowid)
                if published:
                    # Backfill after publication: sealed immediately and for
                    # good, because it documents the published bulletin.
                    conn.execute(
                        "UPDATE rosters SET sealed_at=?, sealed_by=? WHERE id=?",
                        (created_at, token_id, roster_id),
                    )
        finally:
            conn.close()

        row = self._roster_by_id(roster_id)
        result = self.get_roster(quarter)
        result["roster"] = self._roster_summary(row)
        result["roster_id"] = roster_id
        result["replaced_roster_id"] = previous_id
        result["backfilled"] = published
        result["note"] = (
            "roster sealed against the published bulletin"
            if published else
            "roster saved; it will be sealed when the quarter is published"
        )
        return result

    def _roster_by_id(self, roster_id: int):
        from .db import connect

        conn = connect(self.db_path)
        try:
            return conn.execute("SELECT * FROM rosters WHERE id=?",
                                (roster_id,)).fetchone()
        finally:
            conn.close()

    # ---------------------------------------------------------------- review

    CLASSIFICATION_LABELS = {
        "repeat": "再次受助",
        "first": "首次受助",
        "pending": "待核",
    }

    def _prior_roster_snapshot(self, conn, quarter: str):
        """Sealed rosters of earlier quarters in the same calendar year.

        Only *published* earlier quarters are considered part of the year's
        record; a quarter with no bulletin had no relief round.  A published
        quarter without a sealed roster is a data gap ("缺档").  All reads
        happen on the caller's connection inside one read transaction, so the
        whole comparison comes from a single point in time.
        """
        year = quarter[:4]
        quarter_number = int(quarter[-1])
        published: list[str] = []
        sealed: dict[str, dict[str, dict]] = {}
        missing: list[str] = []
        for number in range(1, quarter_number):
            earlier = f"{year}Q{number}"
            bulletin = self._bulletin_row(conn, earlier)
            if bulletin is None:
                continue
            published.append(earlier)
            row = self._roster_sealed(conn, earlier)
            if row is None:
                missing.append(earlier)
                continue
            entries = json.loads(row["entries_json"])
            sealed[earlier] = {e["enterprise_no"]: e for e in entries}
        return published, sealed, missing

    def review(self, quarter: str, enterprise_nos: list[str] | None = None,
               district: str | None = None, industry: str | None = None,
               classification: str | None = None) -> dict[str, Any]:
        """Classify each enterprise in a published quarter's sealed roster.

        ``repeat``  -- seen in a sealed roster of a (chronologically) earlier
                       quarter this year
        ``first``   -- not seen, and every earlier published quarter this year
                       has a sealed roster
        ``pending`` -- not seen, but at least one earlier quarter is missing
                       its roster; those quarters are listed

        A missing roster for the queried quarter reports only that gap and
        yields no classifications.
        """
        from .db import connect

        wanted: list[str] = []
        for raw in enterprise_nos or []:
            for part in str(raw).split(","):
                part = part.strip()
                if part:
                    wanted.append(part)
        wanted_set = set(wanted) if wanted else None
        wanted_classification = (classification or "").strip()
        # Accept both the machine code and the Chinese label as a filter.
        if wanted_classification in self.CLASSIFICATION_LABELS:
            classification_filter = wanted_classification
        else:
            classification_filter = next(
                (code for code, label in self.CLASSIFICATION_LABELS.items()
                 if label == wanted_classification),
                None,
            )
        if wanted_classification and classification_filter is None:
            raise ApiError(
                422, "invalid_classification",
                "classification must be one of repeat, first or pending",
                {"classification": classification,
                 "allowed": list(self.CLASSIFICATION_LABELS)},
            )

        conn = connect(self.db_path)
        try:
            with snapshot(conn):
                self._quarter_row(conn, quarter)
                bulletin = self._bulletin_row(conn, quarter)
                if bulletin is None:
                    raise conflict(
                        "quarter_not_published",
                        "enterprise classification is only available for a "
                        "published quarter",
                        {"quarter": quarter},
                    )
                sealed = self._roster_sealed(conn, quarter)
                if sealed is None:
                    return {
                        "quarter": quarter,
                        "status": "missing_roster",
                        "available": False,
                        "published": True,
                        "published_detail_version":
                            bulletin["detail_version"],
                        "roster": None,
                        "missing_quarters": [quarter],
                        "enterprises": [],
                        "not_in_roster": wanted if wanted_set else [],
                        "summary": self._classification_summary([]),
                        "note": "the published quarter has no sealed roster; "
                                "submit one for detail version "
                                f"{bulletin['detail_version']} to backfill it",
                    }

                published_prior, sealed_prior, missing_prior = \
                    self._prior_roster_snapshot(conn, quarter)
                entries = json.loads(sealed["entries_json"])
                # An enterprise seen in any earlier sealed roster has already
                # received relief this year, regardless of district/industry.
                seen_quarters: dict[str, list[str]] = {}
                for earlier, by_number in sealed_prior.items():
                    for number in by_number:
                        seen_quarters.setdefault(number, []).append(earlier)

                roster_numbers = {entry["enterprise_no"] for entry in entries}
                not_in_roster = sorted(wanted_set - roster_numbers) \
                    if wanted_set else []
                results = []
                for entry in entries:
                    number = entry["enterprise_no"]
                    seen_in = sorted(seen_quarters.get(number, []))
                    if seen_in:
                        code = "repeat"
                        missing_for_row: list[str] = []
                    elif missing_prior:
                        code = "pending"
                        missing_for_row = list(missing_prior)
                    else:
                        code = "first"
                        missing_for_row = []
                    if wanted_set is not None and number not in wanted_set:
                        continue
                    if district is not None and entry["district"] != district:
                        continue
                    if industry is not None and entry["industry"] != industry:
                        continue
                    if classification_filter and code != classification_filter:
                        continue
                    results.append({
                        "enterprise_no": number,
                        "district": entry["district"],
                        "industry": entry["industry"],
                        "classification": code,
                        "classification_label":
                            self.CLASSIFICATION_LABELS[code],
                        "seen_in": seen_in,
                        "missing_quarters": missing_for_row,
                    })
        finally:
            conn.close()

        return {
            "quarter": quarter,
            "status": "ok",
            "available": True,
            "published": True,
            "published_detail_version": bulletin["detail_version"],
            "roster": self._roster_summary(sealed),
            "year": quarter[:4],
            "prior_quarters": published_prior,
            "missing_quarters": missing_prior,
            "enterprises": results,
            # Requested numbers that did not appear in this quarter's sealed
            # roster; they are not classified here at all.
            "not_in_roster": not_in_roster,
            "summary": self._classification_summary(results),
        }

    def _classification_summary(self, rows: list[dict]) -> dict[str, int]:
        summary = {"total": len(rows)}
        for code in self.CLASSIFICATION_LABELS:
            summary[code] = sum(1 for row in rows
                                if row["classification"] == code)
        return summary

    def roster_entries(self, quarter: str, roster_id: int | None = None,
                       include_entries: bool = False) -> dict[str, Any]:
        """Editor helper: inspect the draft or the sealed roster."""
        from .db import connect

        conn = connect(self.db_path)
        try:
            self._quarter_row(conn, quarter)
            if roster_id is not None:
                row = self._roster_row(conn, quarter, roster_id)
            else:
                # A sealed roster is the official document and takes priority;
                # before publication it is always the live draft.
                row = self._roster_sealed(conn, quarter) or \
                    self._roster_live(conn, quarter)
            if row is None:
                raise not_found("roster", quarter)
            breadcrumb = self._roster_summary(row)
        finally:
            conn.close()
        if include_entries:
            breadcrumb["entries"] = json.loads(row["entries_json"])
        return breadcrumb

    # ------------------------------------------------------------------- mask

    def put_mask(self, quarter: str, body: MaskSubmission,
                 token_id: int | None) -> dict[str, Any]:
        from .db import connect

        conn = connect(self.db_path)
        try:
            with transaction(conn):
                self._quarter_row(conn, quarter)
                latest = self._latest_detail(conn, quarter)
                if latest is None:
                    raise ApiError(409, "detail_required",
                                   "submit a detail version before masking")
                if body.detail_version is not None and \
                        body.detail_version != latest["version"]:
                    raise conflict(
                        "stale_detail_version",
                        "the mask targets an outdated detail version",
                        {"submitted_for": body.detail_version,
                         "current_detail_version": latest["version"]},
                    )

                values = json.loads(latest["values_json"])
                must_public = _cells(json.loads(latest["must_public"]))
                n_rows, n_cols = len(values), len(values[0])
                cells = _cells(body.cells)
                for r, c in cells:
                    if not (0 <= r < n_rows and 0 <= c < n_cols):
                        raise ApiError(422, "cell_out_of_range",
                                       f"mask cell ({r},{c}) is outside the "
                                       f"{n_rows}x{n_cols} table",
                                       {"row": r, "col": c})

                issues = []
                for r, c in sorted(cells & must_public):
                    issues.append({"kind": "must_public_cell_masked",
                                   "row": r, "col": c,
                                   "message": "cell is required to be public"})
                for r, c in sorted(suppression.sensitive_cells(values) - cells):
                    if (r, c) in must_public:
                        continue
                    issues.append({
                        "kind": "sensitive_cell_visible", "row": r, "col": c,
                        "value": values[r][c],
                        "message": "cells with 1-4 households must be masked",
                    })
                if issues:
                    raise conflict(
                        "mask_conflict",
                        "the masking conflicts with the published rules",
                        {
                            "cells": self._cell_list(
                                {(i["row"], i["col"]) for i in issues}
                            ),
                            "issues": issues,
                        },
                    )

                analysis = suppression.analyze(values, cells, must_public)
                previous = self._mask_row(conn, quarter, latest["version"])
                mask_version = (previous["mask_version"] + 1) if previous else 1
                conn.execute(
                    "INSERT INTO mask_plans(quarter, detail_version, "
                    "mask_version, cells_json, updated_at, updated_by) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(quarter, detail_version) "
                    "DO UPDATE SET mask_version=excluded.mask_version, "
                    "cells_json=excluded.cells_json, "
                    "updated_at=excluded.updated_at, "
                    "updated_by=excluded.updated_by",
                    (
                        quarter, latest["version"], mask_version,
                        json.dumps(sorted([r, c] for r, c in cells)),
                        now(), token_id,
                    ),
                )
        finally:
            conn.close()

        state = self.get_admin_state(quarter)
        state["mask_version"] = mask_version
        state["analysis"] = analysis.as_dict()
        state["preview"] = [issue.as_dict() for issue in analysis.issues]
        return state

    # ------------------------------------------------------------- suggestion

    def suggest(self, quarter: str, detail_version: int | None,
                cells: list[list[int]] | None) -> dict[str, Any]:
        from .db import connect

        conn = connect(self.db_path)
        try:
            self._quarter_row(conn, quarter)
            latest = self._latest_detail(conn, quarter)
            if latest is None:
                raise ApiError(409, "detail_required",
                               "submit a detail version before requesting "
                               "suppression advice")
            if detail_version is not None and detail_version != latest["version"]:
                raise conflict(
                    "stale_detail_version",
                    "suppression advice is only available for the current "
                    "detail version",
                    {"requested": detail_version,
                     "current_detail_version": latest["version"]},
                )
            values = json.loads(latest["values_json"])
            must_public = _cells(json.loads(latest["must_public"]))
            if cells is None:
                stored = self._mask_row(conn, quarter, latest["version"])
                base = (_cells(json.loads(stored["cells_json"]))
                        if stored else suppression.default_mask(values, must_public))
            else:
                base = _cells(cells)
                n_rows, n_cols = len(values), len(values[0])
                for r, c in base:
                    if not (0 <= r < n_rows and 0 <= c < n_cols):
                        raise ApiError(422, "cell_out_of_range",
                                       f"cell ({r},{c}) is outside the "
                                       f"{n_rows}x{n_cols} table",
                                       {"row": r, "col": c})
        finally:
            conn.close()

        suggestion = suppression.suggest(values, base, must_public)
        result = suggestion.as_dict()
        result.update({"quarter": quarter,
                       "detail_version": latest["version"]})
        return result

    # ---------------------------------------------------------------- publish

    def publish(self, quarter: str, body: PublishRequest,
                token_id: int | None) -> dict[str, Any]:
        from .db import connect

        conn = connect(self.db_path)
        try:
            with transaction(conn):
                q = self._quarter_row(conn, quarter)
                existing = self._bulletin_row(conn, quarter)
                if existing is not None:
                    raise conflict(
                        "already_published",
                        f"{quarter} already has a published bulletin; a quarter "
                        f"is published exactly once",
                        {"quarter": quarter,
                         "published_at": existing["published_at"],
                         "detail_version": existing["detail_version"]},
                    )
                latest = self._latest_detail(conn, quarter)
                if latest is None:
                    raise ApiError(409, "detail_required",
                                   "submit a detail version before publishing")
                if body.detail_version is not None and \
                        body.detail_version != latest["version"]:
                    raise conflict(
                        "stale_detail_version",
                        "refusing to publish an outdated detail version",
                        {"submitted_for": body.detail_version,
                         "current_detail_version": latest["version"]},
                    )
                mask_row = self._mask_row(conn, quarter, latest["version"])
                if mask_row is None:
                    older = conn.execute(
                        "SELECT mask_version, detail_version FROM mask_plans "
                        "WHERE quarter=? AND detail_version<? "
                        "ORDER BY detail_version DESC LIMIT 1",
                        (quarter, latest["version"]),
                    ).fetchone()
                    if older is not None:
                        raise conflict(
                            "mask_plan_superseded",
                            "the masking plan belongs to an outdated detail "
                            "version and cannot be published",
                            {
                                "superseded_mask_version": older["mask_version"],
                                "superseded_detail_version":
                                    older["detail_version"],
                                "current_detail_version": latest["version"],
                                "hint": "review the mask again, then publish",
                            },
                        )
                    raise conflict(
                        "mask_required",
                        "no masking plan exists for the current detail version",
                        {"detail_version": latest["version"]},
                    )
                if body.mask_version is not None and \
                        body.mask_version != mask_row["mask_version"]:
                    raise conflict(
                        "stale_mask_version",
                        "the masking plan changed since it was reviewed",
                        {"submitted_for": body.mask_version,
                         "current_mask_version": mask_row["mask_version"]},
                    )

                values = json.loads(latest["values_json"])
                must_public = _cells(json.loads(latest["must_public"]))
                masked = _cells(json.loads(mask_row["cells_json"]))
                row_totals = json.loads(q["row_totals"])
                col_totals = json.loads(q["col_totals"])

                validation = suppression.analyze(values, masked, must_public)
                if not validation.valid:
                    conflict_cells = [
                        {"row": r, "col": c} for r, c in validation.conflict_cells
                    ]
                    raise conflict(
                        "mask_conflict",
                        "publication blocked: the masking does not protect every "
                        "masked cell (or conflicts with the must-public list)",
                        {
                            "cells": conflict_cells,
                            "issues": [i.as_dict() for i in validation.issues],
                            "detail_version": latest["version"],
                            "mask_version": mask_row["mask_version"],
                            "hint": "call the suppression-advice endpoint to "
                                    "obtain supplementary cells to mask",
                        },
                    )

                payload = self._build_payload(
                    quarter, q, values, row_totals, col_totals, masked,
                )
                # A roster that matches the detail being published is sealed in
                # the same transaction; one for an older detail version is not
                # sealed (it no longer describes the published bulletin) and is
                # reported below.  A missing roster never blocks publication.
                roster = self._roster_live(conn, quarter)
                sealed_roster = None
                roster_note_override = None
                if roster is not None and \
                        roster["detail_version"] == latest["version"]:
                    conn.execute(
                        "UPDATE rosters SET status='sealed', sealed_at=?, "
                        "sealed_by=? WHERE id=?",
                        (now(), token_id, roster["id"]),
                    )
                    sealed_roster = self._roster_row(
                        conn, quarter, roster["id"])
                elif roster is not None:
                    # Different detail version: the draft no longer describes
                    # the bulletin.  Retire it so the editor is not shown a
                    # stale draft next to a published bulletin.
                    conn.execute(
                        "UPDATE rosters SET status='superseded' WHERE id=?",
                        (roster["id"],),
                    )
                    roster_note_override = (
                        "the submitted roster was for detail version "
                        f"{roster['detail_version']} and was not sealed; "
                        f"supply one for version {latest['version']} instead"
                    )
                try:
                    conn.execute(
                        "INSERT INTO bulletins(quarter, detail_version, "
                        "mask_version, payload_json, published_at, published_by) "
                        "VALUES(?,?,?,?,?,?)",
                        (
                            quarter,
                            latest["version"],
                            mask_row["mask_version"],
                            json.dumps(payload),
                            now(),
                            token_id,
                        ),
                    )
                except Exception as exc:  # UNIQUE(quarter) guard for races
                    if "UNIQUE" in str(exc).upper():
                        raise conflict(
                            "already_published",
                            f"{quarter} was published concurrently by another "
                            f"editor",
                            {"quarter": quarter},
                        ) from exc
                    raise
        finally:
            conn.close()

        result = dict(payload)
        result["roster"] = (
            self._roster_summary(sealed_roster) if sealed_roster else None
        )
        result["roster_id"] = sealed_roster["id"] if sealed_roster else None
        result["roster_missing"] = sealed_roster is None
        if sealed_roster is not None:
            result["roster_status"] = "sealed"
            result["roster_note"] = (
                f"roster {sealed_roster['id']} sealed for detail version "
                f"{sealed_roster['detail_version']}"
            )
        else:
            result["roster_status"] = "missing"
            result["roster_note"] = (
                roster_note_override or
                "no roster was submitted for this detail version; publication "
                "proceeded. Submit one roster for the published detail version "
                "to backfill it."
            )
            result["backfill_available"] = True
            result["published_detail_version"] = latest["version"]
        return result

    @staticmethod
    def _build_payload(quarter, q, values, row_totals, col_totals,
                       masked) -> dict[str, Any]:
        districts = json.loads(q["district_labels"])
        industries = json.loads(q["industry_labels"])
        visible = [
            [None if (i, j) in masked else values[i][j]
             for j in range(len(industries))]
            for i in range(len(districts))
        ]
        return {
            "quarter": quarter,
            "districts": [
                {"name": name, "total": row_totals[i]}
                for i, name in enumerate(districts)
            ],
            "industries": [
                {"name": name, "total": col_totals[j]}
                for j, name in enumerate(industries)
            ],
            "row_totals": row_totals,
            "col_totals": col_totals,
            "grand_total": sum(row_totals),
            # Only published totals and disclosed cells leave the server.
            # ``None`` marks a cell that is not disclosed.
            "cells": visible,
            "published_at": now(),
        }

    # ----------------------------------------------------------------- reads

    def get_public(self, quarter: str) -> dict[str, Any]:
        from .db import connect

        conn = connect(self.db_path)
        try:
            row = self._bulletin_row(conn, quarter)
            if row is None:
                raise not_found("bulletin", quarter)
            return json.loads(row["payload_json"])
        finally:
            conn.close()

    def list_public(self) -> list[dict[str, Any]]:
        from .db import connect

        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT quarter, payload_json FROM bulletins ORDER BY quarter"
            ).fetchall()
        finally:
            conn.close()
        out = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            out.append({
                "quarter": row["quarter"],
                "grand_total": payload["grand_total"],
                "published_at": payload["published_at"],
            })
        return out

    def get_admin_state(self, quarter: str) -> dict[str, Any]:
        """Editor-only view: versions plus validation of the current mask."""
        from .db import connect

        conn = connect(self.db_path)
        try:
            q = self._quarter_row(conn, quarter)
            latest = self._latest_detail(conn, quarter)
            mask_row = (self._mask_row(conn, quarter, latest["version"])
                        if latest else None)
            bulletin = self._bulletin_row(conn, quarter)
            versions = conn.execute(
                "SELECT version, created_at FROM detail_versions "
                "WHERE quarter=? ORDER BY version",
                (quarter,),
            ).fetchall()
            roster_state = self._get_roster_state(conn, quarter)
        finally:
            conn.close()

        state: dict[str, Any] = {
            "quarter": quarter,
            "districts": json.loads(q["district_labels"]),
            "industries": json.loads(q["industry_labels"]),
            "row_totals": json.loads(q["row_totals"]),
            "col_totals": json.loads(q["col_totals"]),
            "detail_versions": [
                {"version": row["version"], "created_at": row["created_at"]}
                for row in versions
            ],
            "current_detail_version": latest["version"] if latest else None,
            "mask_version": mask_row["mask_version"] if mask_row else None,
            "masked_cells": (
                [{"row": r, "col": c}
                 for r, c in json.loads(mask_row["cells_json"])]
                if mask_row else []
            ),
            "published": bulletin is not None,
            "published_at": bulletin["published_at"] if bulletin else None,
            "bulletin_detail_version": (
                bulletin["detail_version"] if bulletin else None
            ),
            "roster": roster_state,
        }
        if latest and mask_row:
            values = json.loads(latest["values_json"])
            must_public = _cells(json.loads(latest["must_public"]))
            masked = _cells(json.loads(mask_row["cells_json"]))
            state["analysis"] = suppression.analyze(
                values, masked, must_public).as_dict()
        return state

    def _get_roster_state(self, conn, quarter: str) -> dict[str, Any]:
        """Roster bookkeeping embedded into every editor quarter view."""
        live = self._roster_live(conn, quarter)
        sealed = self._roster_sealed(conn, quarter)
        return {
            "draft": self._roster_summary(live) if live else None,
            "sealed": self._roster_summary(sealed) if sealed else None,
        }

    # ------------------------------------------------------------------ auth

    def auth(self, token: str | None) -> int:
        from .db import connect

        if not token:
            raise ApiError(401, "token_required",
                           "an editor token is required",
                           {"header": "Authorization: Bearer <token>"})
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT id FROM editor_tokens WHERE token_hash=? "
                "AND revoked_at IS NULL",
                (hash_token(token),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ApiError(403, "invalid_token", "the editor token is not valid")
        return int(row["id"])
