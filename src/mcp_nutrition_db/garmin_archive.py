"""Garmin recording inventory, independent of accounting and reconciliation."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from .database import Database
from .serialization import canonical_json, timestamp
from .training_details import METRICS, number


def record(db: sqlite3.Connection, account: str, facts: dict[str, Any], now: str) -> bool:
    """Return true for a new or changed GPS recording, never for a cache miss alone."""
    key = (account, facts["external_id"])
    if not facts.get("occurred_at") or "unverified_identity" in facts["issues"]:
        return False
    row = db.execute(
        "SELECT raw_json FROM garmin_archive WHERE account_id=? AND external_id=?", key
    ).fetchone()
    old = json.loads(row[0]) if row else {}
    raw = facts["raw"]
    if raw == old:
        return False
    # Listing and detail responses use different precision. Compare like with like.
    changed = not row or any(
        old.get(k) is not None and raw.get(k) is not None and old[k] != raw[k]
        for k in ("listing_track_hash", "track_hash")
    )
    if not old.get("listing_track_hash") and not old.get("track_hash"):
        changed = changed or any(
            old.get(k) != raw.get(k)
            for k in ("startTimeGMT", "duration", "movingDuration", "distance")
            if k in old and k in raw
        )
    if raw.get("hasPolyline") is False or changed:
        db.execute("DELETE FROM garmin_tracks WHERE account_id=? AND external_id=?", key)
    db.execute(
        "INSERT INTO garmin_archive VALUES(?,?,?,?,?) ON CONFLICT(account_id,external_id) "
        "DO UPDATE SET occurred_at=excluded.occurred_at,raw_json=excluded.raw_json,"
        "fetched_at=excluded.fetched_at",
        (*key, facts["occurred_at"], canonical_json(raw), now),
    )
    return bool(raw.get("hasPolyline") and (changed or old.get("hasPolyline") is False))


def list_activities(
    database: Database,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    activity_type: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    clauses = ["1"]
    values: list[Any] = []
    for op, value in ((">=", start), ("<", end)):
        if value is not None:
            if value.tzinfo is None:
                raise ValueError("Use timezone-aware timestamps")
            clauses.append(f"a.occurred_at {op} ?")
            values.append(timestamp(value))
    if start and end and start >= end:
        raise ValueError("start must precede end")
    if activity_type:
        clauses.append("json_extract(a.raw_json,'$.activityType.typeKey')=? COLLATE NOCASE")
        values.append(activity_type)
    if cursor:
        clauses.append(
            "(a.occurred_at,a.external_id)<(SELECT occurred_at,external_id "
            "FROM garmin_archive WHERE external_id=?)"
        )
        values.append(cursor)
    with database.connection() as db:
        rows = db.execute(
            "SELECT a.*,g.sha256,t.training_id FROM garmin_archive a "
            "LEFT JOIN garmin_tracks g USING(account_id,external_id) "
            "LEFT JOIN external_records e USING(account_id,external_id) "
            "LEFT JOIN trainings t ON t.training_id=e.training_id AND t.deleted_at IS NULL "
            "WHERE "
            + " AND ".join(clauses)
            + " ORDER BY a.occurred_at DESC,a.external_id DESC LIMIT ?",
            [*values, limit + 1],
        ).fetchall()
    items = []
    for row in rows[:limit]:
        raw = json.loads(row["raw_json"])
        kind = raw.get("activityType")
        items.append(
            {
                "activity_id": row["external_id"],
                "training_id": row["training_id"],
                "occurred_at": row["occurred_at"],
                "name": raw.get("activityName"),
                "activity_type": kind.get("typeKey") if isinstance(kind, dict) else kind,
                "has_polyline": raw.get("hasPolyline"),
                "gpx_available": row["sha256"] is not None,
                "metrics": {
                    name: n
                    for key, name in METRICS.items()
                    if (n := number(raw.get(key))) is not None
                },
            }
        )
    return {
        "activities": items,
        "next_cursor": rows[limit - 1]["external_id"] if len(rows) > limit else None,
    }
