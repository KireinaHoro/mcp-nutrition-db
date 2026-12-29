"""Explicit refresh of one already-linked recording using the importer's session."""

from __future__ import annotations

import os
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

from .garmin import GarminAdapter, normalize
from .garmin_archive import record
from .garmin_auth import private_write, record_auth_failure, resume, seed_session, session_lock
from .garmin_import import GarminImporter
from .gpx import encode_track, save
from .repository import NutritionRepository
from .serialization import canonical_json, timestamp


def linked(db: sqlite3.Connection, training_id: str, account: str) -> str:
    row = db.execute(
        "SELECT external_id FROM external_records JOIN trainings USING(training_id) "
        "WHERE account_id=? AND training_id=? AND suppressed=0 AND deleted_at IS NULL",
        (account, training_id),
    ).fetchone()
    if not row:
        raise ValueError("A live training linked to this Garmin account is required")
    return str(row[0])


def summary(training: dict[str, Any]) -> dict[str, Any]:
    return {
        k: training[k]
        for k in (
            "revision",
            "occurred_at",
            "duration_minutes",
            "reported_burn_kcal",
            "credited_burn_kcal",
        )
    }


def refresh_one(
    repository: NutritionRepository, provider: GarminAdapter, training_id: str
) -> dict[str, Any]:
    importer = GarminImporter(repository, provider)
    with repository.database.connection() as db:
        identity = linked(db, training_id, provider.account_id)
    raw = provider.detail(identity, {})
    facts = normalize("activity", raw, importer.validation())
    payload = None
    if not facts["issues"] and raw.get("hasPolyline"):
        payload = encode_track(provider.gpx(identity))
    with repository.database.connection(write=True) as db:
        if linked(db, training_id, provider.account_id) != identity:
            raise ValueError("Garmin link changed during refresh")
        before = repository._get_training(db, training_id)
        record(db, provider.account_id, facts, timestamp(repository.clock()))
        status = importer._store(db, "activity", facts)
        if payload:
            save(db, provider.account_id, identity, timestamp(repository.clock()), payload)
        else:
            db.execute(
                "DELETE FROM garmin_tracks WHERE account_id=? AND external_id=?",
                (provider.account_id, identity),
            )
        after = repository._get_training(db, training_id)
        return {
            "training_id": training_id,
            "status": status,
            "before": summary(before),
            "after": summary(after),
            "gpx_available": status == "imported" and payload is not None,
            "issues": facts["issues"],
        }


def refresh_training(repository: NutritionRepository, training_id: str) -> dict[str, Any]:
    directory = os.environ.get("MCP_NUTRITION_GARMIN_STATE")
    if not directory:
        raise ValueError("Garmin refresh is not configured")
    state = Path(directory)
    with session_lock(state):
        metadata = seed_session(state, None)
        account = metadata["account_id"]
        with repository.database.connection() as db:
            linked(db, training_id, account)
        api = resume(state, metadata)
        try:
            return refresh_one(repository, GarminAdapter(api, account), training_id)
        except Exception as error:
            if "TooManyRequests" in type(error).__name__:
                metadata["next_attempt_at"] = timestamp(repository.clock() + timedelta(hours=1))
                private_write(state / "account.json", canonical_json(metadata))
                raise ValueError("Garmin rate limit reached. Retry after one hour.") from None
            if "Authentication" in type(error).__name__:
                record_auth_failure(state, metadata)
            raise ValueError("Garmin refresh failed. No training changes committed.") from None
        finally:
            private_write(state / "tokens.json", api.client.dumps())
