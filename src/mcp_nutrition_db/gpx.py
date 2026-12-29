"""Bounded Garmin track downloads. The source of truth is the linked training."""

from __future__ import annotations

import base64
import gzip
import hashlib
import sqlite3
from datetime import timedelta
from typing import Any
from xml.etree import ElementTree

from .database import Database
from .garmin import GarminAdapter
from .serialization import timestamp

LINKS = """
FROM external_records e JOIN trainings t USING(training_id)
JOIN import_staging s ON s.account_id=e.account_id AND s.external_id=e.external_id
 AND s.stream='activity'
LEFT JOIN training_gpx g ON g.training_id=t.training_id
WHERE e.suppressed=0 AND t.deleted_at IS NULL AND s.status='imported'
"""


def invalidate(db: sqlite3.Connection, account: str, identity: str, track: str | None) -> None:
    db.execute(
        "DELETE FROM training_gpx WHERE training_id IN (SELECT training_id "
        "FROM external_records WHERE account_id=? AND external_id=?) AND track_hash IS NOT ?",
        (account, identity, track),
    )


def encode_track(data: bytes) -> tuple[bytes, int, str]:
    if not data or len(data) > 32 * 1024 * 1024 or b"<!DOCTYPE" in data.upper() or b"\x00" in data:
        raise ValueError("Unsupported Garmin GPX response")
    try:
        root = ElementTree.fromstring(data.decode("utf-8"))
    except (ElementTree.ParseError, UnicodeError) as exc:
        raise ValueError("Invalid Garmin GPX response") from exc
    if root.tag.split("}")[-1] != "gpx" or root.find(".//{*}trkpt") is None:
        raise ValueError("No Garmin track points available")
    return (
        gzip.compress(data, compresslevel=6, mtime=0),
        len(data),
        hashlib.sha256(data).hexdigest(),
    )


def save(
    db: sqlite3.Connection,
    training_id: str,
    track: str,
    now: str,
    payload: tuple[bytes, int, str] | None,
    retry: str | None = None,
) -> None:
    db.execute(
        "INSERT OR REPLACE INTO training_gpx VALUES (?,?,?,?,?,?,?)",
        (training_id, track, *(payload or (None, None, None)), now, retry),
    )


def backfill(database: Database, provider: GarminAdapter) -> dict[str, int]:
    with database.connection() as db:
        rows = db.execute(
            """SELECT t.training_id,e.external_id,
            coalesce(json_extract(s.facts_json,'$.raw.track_hash'),s.source_hash) AS fingerprint
            """
            + LINKS
            + """ AND e.account_id=? AND (g.training_id IS NULL OR g.retry_at<=?)
            AND coalesce(json_extract(s.facts_json,'$.raw.hasPolyline'),1)
            ORDER BY t.occurred_at_utc DESC LIMIT 2""",
            (provider.account_id, timestamp(database.clock())),
        ).fetchall()
    counts = {"saved": 0, "deferred": 0}
    for row in rows:
        payload = None
        try:
            payload = encode_track(provider.gpx(row["external_id"]))
        except Exception as exc:
            if "TooManyRequests" in type(exc).__name__ or "Authentication" in type(exc).__name__:
                raise
        now = database.clock()
        with database.connection(write=True) as db:
            if not db.execute(
                "SELECT 1 " + LINKS + " AND t.training_id=? AND e.account_id=? "
                "AND e.external_id=? AND coalesce(json_extract(s.facts_json,'$.raw.track_hash'),"
                "s.source_hash)=?",
                (row["training_id"], provider.account_id, row["external_id"], row["fingerprint"]),
            ).fetchone():
                continue
            save(
                db,
                row["training_id"],
                row["fingerprint"],
                timestamp(now),
                payload,
                None if payload else timestamp(now + timedelta(days=7)),
            )
            counts["saved" if payload else "deferred"] += 1
    return counts


CHUNK_BYTES = 12 * 1024


def export_track(
    database: Database, training_id: str, offset: int = 0, sha256: str | None = None
) -> dict[str, Any]:
    """Offsets index compressed bytes. Require a stable original digest across chunks."""
    if offset < 0 or (offset and not sha256):
        raise ValueError("Supply a nonnegative offset and the initial sha256 for continuation")
    with database.connection() as db:
        row = db.execute(
            "SELECT e.external_id,g.sha256,g.original_size,g.fetched_at,"
            "length(g.gpx_gzip) AS size,substr(g.gpx_gzip,?,?) AS chunk "
            + LINKS
            + " AND t.training_id=? AND g.gpx_gzip IS NOT NULL",
            (offset + 1, CHUNK_BYTES, training_id),
        ).fetchone()
    if not row:
        raise ValueError("No cached GPX for this training. Check GPS availability and sync status.")
    if sha256 is not None and sha256 != row["sha256"]:
        raise ValueError("GPX changed. Restart export from offset zero.")
    if offset >= row["size"]:
        raise ValueError("Offset outside GPX archive")
    end = offset + len(row["chunk"])
    return {
        "training_id": training_id,
        "filename": f"garmin-{row['external_id']}.gpx",
        "sha256": row["sha256"],
        "original_bytes": row["original_size"],
        "compressed_bytes": row["size"],
        "fetched_at": row["fetched_at"],
        "offset": offset,
        "next_offset": end if end < row["size"] else None,
        "gzip_base64": base64.b64encode(row["chunk"]).decode("ascii"),
    }
