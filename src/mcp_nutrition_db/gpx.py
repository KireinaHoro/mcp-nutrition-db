"""Bounded Garmin track downloads. Tracks belong to Garmin activities."""

from __future__ import annotations

import base64
import gzip
import hashlib
import sqlite3
from typing import Any
from xml.etree import ElementTree

from .database import Database
from .garmin import GarminAdapter
from .serialization import timestamp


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
    db: sqlite3.Connection, account: str, identity: str, now: str, payload: tuple[bytes, int, str]
) -> None:
    db.execute(
        "INSERT OR REPLACE INTO garmin_tracks VALUES (?,?,?,?,?,?)",
        (account, identity, *payload, now),
    )


def download(database: Database, provider: GarminAdapter, identity: str) -> None:
    payload = encode_track(provider.gpx(identity))
    with database.connection(write=True) as db:
        save(db, provider.account_id, identity, timestamp(database.clock()), payload)


CHUNK_BYTES = 12 * 1024


def export_track(
    database: Database,
    training_id: str | None = None,
    offset: int = 0,
    sha256: str | None = None,
    *,
    activity_id: str | None = None,
) -> dict[str, Any]:
    """Offsets index compressed bytes. Require a stable original digest across chunks."""
    if offset < 0 or (offset and not sha256):
        raise ValueError("Supply a nonnegative offset and the initial sha256 for continuation")
    if (training_id is None) == (activity_id is None):
        raise ValueError("Specify exactly one training_id or Garmin activity_id")
    with database.connection() as db:
        row = db.execute(
            "SELECT g.external_id,g.sha256,g.original_size,g.fetched_at,"
            "length(g.gpx_gzip) AS size,substr(g.gpx_gzip,?,?) AS chunk "
            "FROM garmin_tracks g LEFT JOIN external_records e USING(account_id,external_id) "
            "LEFT JOIN trainings t ON t.training_id=e.training_id "
            "LEFT JOIN import_staging s ON s.account_id=g.account_id "
            "AND s.external_id=g.external_id AND s.stream='activity' "
            "WHERE g.external_id=? OR (t.training_id=? AND t.deleted_at IS NULL "
            "AND e.suppressed=0 AND s.status='imported')",
            (offset + 1, CHUNK_BYTES, activity_id, training_id),
        ).fetchone()
    if not row:
        raise ValueError("No cached GPX for this activity. Check GPS availability and sync status.")
    if sha256 is not None and sha256 != row["sha256"]:
        raise ValueError("GPX changed. Restart export from offset zero.")
    if offset >= row["size"]:
        raise ValueError("Offset outside GPX archive")
    end = offset + len(row["chunk"])
    return {
        "training_id": training_id,
        "activity_id": row["external_id"],
        "filename": f"garmin-{row['external_id']}.gpx",
        "sha256": row["sha256"],
        "original_bytes": row["original_size"],
        "compressed_bytes": row["size"],
        "fetched_at": row["fetched_at"],
        "offset": offset,
        "next_offset": end if end < row["size"] else None,
        "gzip_base64": base64.b64encode(row["chunk"]).decode("ascii"),
    }
