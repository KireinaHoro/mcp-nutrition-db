import copy
from datetime import date, timedelta

import pytest

from mcp_nutrition_db.body import BodyRepository
from mcp_nutrition_db.garmin import GarminAdapter, normalize
from mcp_nutrition_db.garmin_import import GarminImporter
from mcp_nutrition_db.garmin_reconcile import apply, prepare
from mcp_nutrition_db.models import GoalInput, LogTrainingInput, TrainingChanges

VALIDATION = {
    "login_validated": True,
    "session_restart_validated": True,
    "weight_grams_epoch_ms": True,
    "activity_ids_utc_seconds": True,
    "total_minus_resting": True,
}
ACTIVITY = {
    "activityId": 101,
    "activityName": "Synthetic ride",
    "startTimeGMT": "2026-08-26 18:00:00",
    "movingDuration": 3600,
    "duration": 3700,
    "calories": 700,
    "bmrCalories": 100,
    "activityType": {"typeKey": "cycling"},
    "averagePower": 200,
    "deviceId": 42,
}
WEIGHT = {"samplePk": 201, "date": 1787745600000, "weight": 75000, "sourceType": "INDEX_S2"}


class Provider:
    account_id = "123"

    def __init__(self):
        self.activity_records = [copy.deepcopy(ACTIVITY)]
        self.weight_records = [copy.deepcopy(WEIGHT)]

    def weights(self, start, end):
        return self.weight_records

    def activities(self, start, end):
        return self.activity_records


@pytest.fixture
def importer(repository):
    importer = GarminImporter(repository, Provider())
    importer.register()
    importer.validate(VALIDATION)
    return importer


def sync(importer, **kwargs):
    return importer.sync(start=date(2026, 8, 25), end=date(2026, 8, 27), **kwargs)


def tables(repository, names):
    with repository.database.connection() as db:
        return {name: [tuple(r) for r in db.execute(f"SELECT * FROM {name}")] for name in names}


def test_weight_idempotency_corrections_multiple_readings_no_goal_mutations(importer, repository):
    repository.set_goals(
        GoalInput(
            effective_from=date(2026, 8, 1),
            base_burn_kcal=2100,
            deficit_kcal=250,
            reason="explicit goals",
        )
    )
    before = tables(repository, ["daily_goals", "goal_revisions"])
    sync(importer)
    sync(importer)
    body = BodyRepository(repository.database)
    assert body.latest()["measurement"]["weight_kg"] == 75
    importer.provider.weight_records[0]["weight"] = 74900
    importer.provider.weight_records.append(
        {**WEIGHT, "samplePk": 202, "date": WEIGHT["date"] + 1000}
    )
    sync(importer)
    result = body.list_measurements(limit=1)
    assert result["measurements"][0]["weight_kg"] == 75
    page2 = body.list_measurements(limit=1, cursor=result["next_cursor"])
    assert page2["measurements"][0]["weight_kg"] == 74.9
    assert (
        len(tables(repository, ["body_measurement_revisions"])["body_measurement_revisions"]) == 1
    )
    assert tables(repository, before) == before
    assert not tables(repository, ["trainings"])["trainings"]


def test_dry_run_and_unverified_calories(importer, repository):
    before = tables(repository, ["import_staging", "sync_coverage", "body_measurements"])
    sync(importer, dry_run=True)
    assert tables(repository, before) == before
    raw = copy.deepcopy(ACTIVITY)
    raw.pop("bmrCalories")
    assert (
        "active_calories_unverified_or_nonpositive"
        in normalize("activity", raw, VALIDATION)["issues"]
    )
    raw["bmrCalories"] = 100
    raw["activeCalories"] = 700
    assert "contradictory_calories" in normalize("activity", raw, VALIDATION)["issues"]
    facts = normalize("activity", ACTIVITY, VALIDATION)
    assert facts["confidence"] == "medium"
    assert facts["active_mkcal"] == 600000
    facts = normalize("activity", ACTIVITY, {**VALIDATION, "power_meter_device_ids": ["42"]})
    assert facts["confidence"] == "medium"
    raw = {**ACTIVITY, "movingDuration": 0, "duration": 30}
    assert normalize("activity", raw, VALIDATION)["duration_ms"] == 30000


def approve_all(importer, tmp_path):
    report = importer.report()
    for item in report["activities"]:
        item["action"] = "add"
    for identity in report["local_decisions"]:
        report["local_decisions"][identity] = "preserve"
    plan = prepare(importer, report)
    return apply(importer, plan["plan_id"], approved=True, backup=tmp_path / "backup.sqlite3")


def test_reconcile_refresh_overrides_and_deletion(importer, repository, tmp_path):
    sync(importer)
    result = approve_all(importer, tmp_path)
    training_id = result["changes"][0]["training_id"]
    assert result["changes"][0]["reported_burn_kcal"] == 600
    assert result["changes"][0]["credited_burn_kcal"] == 480
    sync(importer)
    assert repository.get_training(training_id)["revision"] == 1
    current = repository.update_training(
        training_id, 1, "my title", TrainingChanges(activity="Local title")
    )
    importer.provider.activity_records[0]["calories"] = 710
    sync(importer)
    current = repository.get_training(training_id)
    assert current["reported_burn_kcal"] == 610 and current["activity"] == "Local title"
    current = repository.update_training(
        training_id,
        current["revision"],
        "local correction",
        TrainingChanges(reported_burn_kcal=580),
    )
    importer.provider.activity_records[0]["calories"] = 720
    sync(importer)
    assert repository.get_training(training_id)["reported_burn_kcal"] == 580
    assert (
        BodyRepository(repository.database).sync_status()["pending"][0]["status"]
        == "local_override_conflict"
    )
    repository.delete_training(training_id, current["revision"], "exclude this imported workout")
    sync(importer)
    with repository.database.connection() as db:
        assert db.execute("SELECT suppressed FROM external_records").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM trainings").fetchone()[0] == 1


def test_every_manual_record_and_revision_checked(importer, repository, tmp_path):
    local = repository.create_training(
        LogTrainingInput.model_validate(
            {
                "occurred_at": "2026-08-26T08:00:00+02:00",
                "activity": "Morning ride?",
                "duration_minutes": 50,
                "reported_burn_kcal": 550,
                "confidence": "high",
                "measurement_method": "power_meter",
                "source": {"type": "user_provided"},
                "notes": "Keep this note",
            }
        )
    )
    sync(importer)
    report = importer.report()
    assert report["activities"][0]["candidates"][0]["training_id"] == local["training_id"]
    report["activities"][0].update(action="link", training_id=local["training_id"])
    report["local_decisions"][local["training_id"]] = "link"
    plan = prepare(importer, report)
    repository.update_training(
        local["training_id"], 1, "new note", TrainingChanges(notes="New note")
    )
    with pytest.raises(ValueError, match="stale"):
        apply(importer, plan["plan_id"], approved=True, backup=tmp_path / "backup.sqlite3")
    assert repository.get_training(local["training_id"])["reported_burn_kcal"] == 550


def test_pagination_failure_and_disconnect_hint(importer, repository, clock):
    class Broken:
        garmin_connect_activities = "/activities"

        def connectapi(self, *args, **kwargs):
            return [dict(ACTIVITY, activityId=i) for i in range(1, 101)]

        def get_activity(self, identity):
            return dict(ACTIVITY, activityId=identity)

    with pytest.raises(ValueError, match="repeated"):
        GarminAdapter(Broken(), "123").activities(date(2026, 8, 1), date(2026, 8, 31))
    sync(importer)
    clock.value += timedelta(hours=3)
    assert (
        BodyRepository(repository.database).sync_status()["connection_hint"]["state"]
        == "sync_stale"
    )
    with repository.database.connection(write=True) as db:
        db.execute("UPDATE garmin_accounts SET auth_state='reauth_required'")
    assert repository.get_goals()["garmin_connection"]["state"] == "reauth_required"


def test_timezone_dst_and_multisport():
    facts = normalize("activity", {**ACTIVITY, "startTimeGMT": "2026-10-25 01:30:00"}, VALIDATION)
    assert GarminImporter.owned(facts)["occurred_at"] == "2026-10-25T02:30:00+01:00"
    facts = normalize("activity", {**ACTIVITY, "parentId": 999}, VALIDATION)
    assert facts["issues"] == ["multisport_selection_required"]


def test_activation_requires_full_history_and_imports_only_after_cutoff(
    importer, repository, clock, tmp_path
):
    sync(importer)
    approve_all(importer, tmp_path)
    with pytest.raises(ValueError, match="coverage"):
        importer.activate()
    importer.sync()
    # A second full report explicitly retains the existing identity.
    report = importer.report()
    training_id = report["snapshot"]["trainings"][0]["training_id"]
    report["activities"][0].update(action="link", training_id=training_id)
    report["local_decisions"][training_id] = "link"
    plan = prepare(importer, report)
    apply(importer, plan["plan_id"], approved=True, backup=tmp_path / "full-backup.sqlite3")
    activation = importer.activate()
    assert activation["activated_at"]
    assert repository.conversation_status("Europe/Zurich")["weight_budget_review"]["enabled"]
    clock.value += timedelta(days=1)
    importer.provider.activity_records.append(
        {**ACTIVITY, "activityId": 102, "startTimeGMT": "2026-08-28 08:00:00"}
    )
    importer.sync(start=date(2026, 8, 28), end=date(2026, 8, 28))
    importer.sync(start=date(2026, 8, 28), end=date(2026, 8, 28))
    assert len(tables(repository, ["trainings"])["trainings"]) == 2


def test_failed_stream_does_not_advance_coverage(importer, repository):
    def fail(start, end):
        raise RuntimeError("synthetic interrupted page")

    importer.provider.activities = fail
    with pytest.raises(RuntimeError):
        sync(importer)
    with repository.database.connection() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM sync_coverage WHERE stream='activity'").fetchone()[0]
            == 0
        )
        assert (
            db.execute("SELECT COUNT(*) FROM sync_coverage WHERE stream='weight'").fetchone()[0]
            == 1
        )
        assert db.execute("SELECT COUNT(*) FROM trainings").fetchone()[0] == 0


def test_weight_exclusion_is_audited_and_never_changes_goals(importer, repository, tmp_path):
    repository.set_goals(
        GoalInput(
            effective_from=date(2026, 8, 1),
            base_burn_kcal=2100,
            deficit_kcal=250,
            reason="explicit goals",
        )
    )
    before = tables(repository, ["daily_goals", "goal_revisions"])
    sync(importer)
    report = importer.report()
    report["activities"][0]["action"] = "exclude"
    report["weight_decisions"]["201"] = "exclude"
    plan = prepare(importer, report)
    apply(importer, plan["plan_id"], approved=True, backup=tmp_path / "backup.sqlite3")
    sync(importer)
    assert BodyRepository(repository.database).latest()["measurement"] is None
    assert (
        len(tables(repository, ["body_measurement_revisions"])["body_measurement_revisions"]) == 1
    )
    assert tables(repository, before) == before


def test_mapped_identity_cannot_be_added_twice(importer, tmp_path):
    sync(importer)
    approve_all(importer, tmp_path)
    report = importer.report()
    report["activities"][0]["action"] = "add"
    for identity in report["local_decisions"]:
        report["local_decisions"][identity] = "preserve"
    with pytest.raises(ValueError, match="retain"):
        prepare(importer, report)


def test_remote_change_invalidates_approved_plan_before_local_write(importer, repository, tmp_path):
    sync(importer)
    report = importer.report()
    report["activities"][0]["action"] = "add"
    plan = prepare(importer, report)
    importer.provider.activity_records[0]["calories"] += 10
    before = tables(repository, ["trainings", "external_records"])
    with pytest.raises(ValueError, match="remote source"):
        apply(importer, plan["plan_id"], approved=True, backup=tmp_path / "backup.sqlite3")
    assert tables(repository, before) == before


def test_reconciliation_does_not_fetch_unreviewed_older_activity_history(
    importer, repository, tmp_path
):
    sync(importer)
    report = importer.report()
    report["activities"][0]["action"] = "add"
    plan = prepare(importer, report)
    importer.provider.activity_records.append(
        {**ACTIVITY, "activityId": 900, "startTimeGMT": "2026-07-01 08:00:00"}
    )
    apply(importer, plan["plan_id"], approved=True, backup=tmp_path / "backup.sqlite3")
    assert len(tables(repository, ["trainings"])["trainings"]) == 1
    ranges = importer.ranges("activity")
    assert min(start for start, end in ranges) == date(2026, 8, 25)


@pytest.mark.parametrize("kind", ["cycling", "road_biking", "indoor_cycling"])
def test_physical_sensor_confidence_and_audited_evidence(importer, repository, tmp_path, kind):
    importer.validate({**VALIDATION, "bike_power_sensor_metadata": True})
    raw = {
        **ACTIVITY,
        "activityType": {"typeKey": kind},
        "sensors": [
            {
                "manufacturer": "Synthetic meter",
                "sourceType": "ANTPLUS",
                "antplusDeviceType": "BIKE_POWER",
            }
        ],
    }
    importer.provider.activity_records = [raw]
    sync(importer)
    result = approve_all(importer, tmp_path)
    training = result["changes"][0]
    assert training["confidence"] == "high"
    assert training["credited_burn_kcal"] == 600
    assert training["measurement_method"] == "power_meter"
    assert "BIKE_POWER" in training["evidence"]["detail"]
    for sensors in ([], None, [{"antplusDeviceType": "HEART_RATE", "sourceType": "ANTPLUS"}]):
        assert (
            normalize("activity", {**raw, "sensors": sensors}, importer.validation())["confidence"]
            == "medium"
        )
    assert normalize("activity", raw, VALIDATION)["confidence"] == "medium"
    assert (
        normalize(
            "activity", {**raw, "activityType": {"typeKey": "running"}}, importer.validation()
        )["confidence"]
        == "medium"
    )


def test_adapter_retains_sensor_provenance_without_serial_numbers():
    class API:
        garmin_connect_activities = "/synthetic"

        def connectapi(self, path, params):
            return [ACTIVITY] if params["start"] == 0 else []

        def get_activity(self, identity):
            return {
                "activityId": 101,
                "metadataDTO": {
                    "sensors": [
                        {
                            "manufacturer": "Synthetic",
                            "sourceType": "ANTPLUS",
                            "antplusDeviceType": "BIKE_POWER",
                            "serialNumber": 12345,
                        }
                    ],
                    "childIds": [102],
                },
                "isMultiSportParent": True,
            }

    row = GarminAdapter(API(), "123").activities(date(2026, 8, 26), date(2026, 8, 26))[0]
    assert "serialNumber" not in row["sensors"][0]
    assert row["isParent"] and row["childIds"] == [102]
    assert "multisport_selection_required" in normalize("activity", row, VALIDATION)["issues"]


def test_garmin_details_enrich_existing_trainings_without_accounting_changes(
    importer, repository, tmp_path
):
    from mcp_nutrition_db.models import CalendarDayWindow, ListTrainingsInput, SummarizeInput

    # A record imported before the richer fields were available.
    sync(importer)
    result = approve_all(importer, tmp_path)
    identity = result["changes"][0]["training_id"]
    repository.update_training(
        identity,
        1,
        "Local evidence",
        TrainingChanges.model_validate(
            {"notes": "Keep my note", "evidence": {"detail": "Keep my evidence"}}
        ),
    )
    before = tables(
        repository, ["trainings", "training_revisions", "daily_goals", "goal_revisions"]
    )
    importer.provider.activity_records[0].update(
        distance=42000,
        averageHR=148,
        maxHR=175,
        averagePower=180,
        maxPower=510,
        normalizedPower=195,
        elevationGain=320,
        averageBikeCadence=84,
        averageSpeed=11.2,
    )
    sync(importer)
    sync(importer)
    window = CalendarDayWindow(
        type="calendar_day", date=date(2026, 8, 26), timezone="Europe/Zurich"
    )
    results = [
        repository.get_training(identity),
        repository.list_trainings(ListTrainingsInput(window=window))["trainings"][0],
        repository.summarize(SummarizeInput(window=window))["groups"][0]["trainings"][0],
    ]
    for training in results:
        details = training["garmin_activity"]
        assert details["metrics"]["distance_m"] == 42000
        assert details["metrics"]["average_hr_bpm"] == 148
        assert details["metrics"]["average_power_w"] == 180
        assert details["metrics"]["normalized_power_w"] == 195
        assert details["metrics"]["elevation_gain_m"] == 320
        assert details["metrics"]["moving_duration_seconds"] == 3600
        assert details["energy"]["active_kcal"] == training["reported_burn_kcal"] == 600
        assert details["energy"]["total_kcal"] == 700
        assert details["energy"]["resting_kcal"] == 100
        assert details["energy"]["mapping"] == "total_minus_resting"
        assert training["calorie_basis"] == "active"
        assert training["credited_burn_kcal"] == 480
        assert training["notes"] == "Keep my note"
        assert training["evidence"]["detail"] == "Keep my evidence"
        assert training["confidence"] == "medium"  # Wattage alone is not a physical sensor.
    assert tables(repository, before) == before

    repository.update_training(
        identity, 2, "Override active burn", TrainingChanges(reported_burn_kcal=550)
    )
    importer.provider.activity_records[0]["calories"] = 800
    sync(importer)
    training = repository.get_training(identity)
    assert training["reported_burn_kcal"] == 550
    assert training["garmin_activity"]["energy"]["active_kcal"] == 700
    assert training["garmin_activity"]["sync_status"] == "local_override_conflict"

    # The MCP response must expose the same provenance, not only internal reads.
    import asyncio

    import httpx

    from mcp_nutrition_db.server import create_server

    app = create_server(repository).streamable_http_app(stateless_http=True, json_response=True)

    async def fetch_tool():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787"
            ) as client,
        ):
            response = await client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "nutrition_get_training",
                        "arguments": {"training_id": identity},
                    },
                },
            )
            assert response.status_code == 200
            data = response.json()["result"]["structuredContent"]
            assert data["garmin_activity"]["metrics"]["average_power_w"] == 180
            assert data["calorie_basis"] == "active"

    asyncio.run(fetch_tool())


def test_optional_garmin_metrics_are_filtered_and_adapter_retains_details():
    from mcp_nutrition_db.training_details import number

    for invalid in (None, True, -1, float("nan"), float("inf"), "not numeric", {}):
        assert number(invalid) is None
    assert number(0) == 0

    class API:
        garmin_connect_activities = "/synthetic"

        def connectapi(self, path, params):
            return [ACTIVITY] if params["start"] == 0 else []

        def get_activity(self, identity):
            return {
                "activityId": 101,
                "summaryDTO": {
                    "distance": 42000,
                    "averageHR": 148,
                    "averagePower": 180,
                    "normalizedPower": 195,
                    "elevationGain": 320,
                    "startLatitude": 42,
                },
            }

    raw = GarminAdapter(API(), "123").activities(date(2026, 8, 26), date(2026, 8, 26))[0]
    assert raw["averagePower"] == 180 and raw["distance"] == 42000
    assert raw["normalizedPower"] == 195
    assert "startLatitude" not in raw
    assert normalize("activity", raw, VALIDATION)["raw"]["averagePower"] == 180


def test_listing_cache_and_short_page():
    class API:
        garmin_connect_activities = "/activities"
        summary = ACTIVITY.copy()

        def connectapi(self, path, params):
            assert params["start"] == 0
            return [self.summary]

        def get_activity(self, identity):
            return self.summary

    api = API()
    provider = GarminAdapter(api, "123")
    day = date(2026, 8, 26)
    cache = {"101": provider.activities(day, day)[0]}
    assert provider.activities(day, day, cache=cache) == list(cache.values())
    api.summary["distance"] = 1234
    assert provider.activities(day, day, cache=cache)[0]["distance"] == 1234
    assert provider.requests["detail"] == 2
    assert provider.requests["cache_hits"] == 1


def test_composition_per_reading(importer, repository):
    body = BodyRepository(repository.database)
    sync(importer)
    assert body.latest()["measurement"]["composition"] == {}
    importer.provider.weight_records[0].update(
        bodyFat=18.2,
        bodyWater=58,
        muscleMass=32000,
        boneMass=3100,
        bmi=23.4,
        physiqueRating=None,
        metabolicAge=-1,
        visceralFat=True,
    )
    sync(importer)
    sync(importer)
    reading = body.list_measurements()["measurements"][0]
    assert reading["revision"] == 2
    assert reading["composition"] == dict(
        body_fat_percent=18.2, body_water_percent=58, muscle_mass_kg=32, bone_mass_kg=3.1, bmi=23.4
    )


def test_garmin_type_filter(importer, repository, tmp_path):
    from mcp_nutrition_db.models import CalendarDayWindow, ListTrainingsInput

    importer.provider.activity_records[0].update(hasPolyline=True, elapsedDuration=3820)
    sync(importer)
    approve_all(importer, tmp_path)
    window = CalendarDayWindow(
        type="calendar_day", date=date(2026, 8, 26), timezone="Europe/Zurich"
    )

    def matches(kind):
        return repository.list_trainings(
            ListTrainingsInput(window=window, garmin_activity_type=kind)
        )["trainings"]

    assert matches("walking") == []
    details = matches("Cycling")[0]["garmin_activity"]
    assert details["activity_type"] == "cycling"
    assert details["has_polyline"]
    assert details["metrics"]["elapsed_duration_seconds"] == 3820


GPX = b'<gpx xmlns="urn:gpx"><trk><trkseg><trkpt lat="0" lon="0"/></trkseg></trk></gpx>'


class ArchiveAPI:
    garmin_connect_activities = "/activities"

    class ActivityDownloadFormat:
        GPX = "gpx"

    def __init__(self):
        self.rows = [
            dict(ACTIVITY, hasPolyline=True),
            dict(ACTIVITY, activityId=102, startTimeGMT="2024-01-02 12:00:00", hasPolyline=True),
            dict(ACTIVITY, activityId=103, hasPolyline=False),
        ]
        self.downloads = []

    def count_activities(self):
        return len(self.rows)

    def connectapi(self, path, params):
        return self.rows[params["start"] : params["start"] + params["limit"]]

    def get_activity(self, identity):
        return next(r for r in self.rows if str(r["activityId"]) == identity)

    def get_weigh_ins(self, start, end):
        return {"dailyWeightSummaries": [{"allWeightMetrics": [dict(WEIGHT, bodyFat=21)]}]}

    def download_activity(self, identity, fmt):
        self.downloads.append(identity)
        return GPX


def test_manual_archive_is_independent(importer, repository, tmp_path):
    from mcp_nutrition_db.garmin_archive import list_activities
    from mcp_nutrition_db.gpx import encode_track, export_track

    sync(importer)
    report = importer.report()
    report["activities"][0]["action"] = "exclude"
    plan = prepare(importer, report)
    apply(importer, plan["plan_id"], approved=True, backup=tmp_path / "exclude.sqlite3")
    before = tables(
        repository, ["trainings", "training_revisions", "external_records", "daily_goals"]
    )
    api = ArchiveAPI()
    importer.provider = GarminAdapter(api, "123")
    assert importer.backfill()["saved"] == 2
    assert importer.backfill()["saved"] == 0
    assert api.downloads == ["101", "102"]
    assert tables(repository, before) == before
    db = repository.database
    assert BodyRepository(db).latest()["measurement"]["composition"]["body_fat_percent"] == 21
    page = list_activities(db, activity_type="cycling", limit=2)
    assert len(page["activities"]) == 2
    assert list_activities(db, cursor=page["next_cursor"])["activities"][0]["activity_id"] == "102"
    assert all(t["training_id"] is None for t in page["activities"])
    assert export_track(db, activity_id="101")["gzip_base64"]
    with pytest.raises(ValueError, match="exactly one"):
        export_track(db, "wrong", activity_id="101")
    with pytest.raises(ValueError):
        encode_track(b"<html/>")


def test_sync_only_downloads_new_and_changed_tracks(importer, repository):
    api = ArchiveAPI()
    api.rows = api.rows[:1]
    importer.provider = GarminAdapter(api, "123")
    importer.sync()
    assert api.downloads == ["101"]
    with repository.database.connection(write=True) as db:
        db.execute("DELETE FROM garmin_tracks")
    importer.sync()
    assert api.downloads == ["101"]
    api.rows[0]["distance"] = 1000
    importer.sync()
    assert api.downloads == ["101", "101"]
    api.rows[0]["hasPolyline"] = False
    importer.sync()
    assert not tables(repository, ["garmin_tracks"])["garmin_tracks"]


def test_export_roundtrip(importer, repository, tmp_path, monkeypatch):
    import base64
    import gzip
    import hashlib

    from mcp_nutrition_db import gpx

    sync(importer)
    identity = approve_all(importer, tmp_path)["changes"][0]["training_id"]
    with repository.database.connection(write=True) as db:
        gpx.save(db, "123", "101", "now", gpx.encode_track(GPX))
    assert repository.get_training(identity)["garmin_activity"]["gpx_available"]
    monkeypatch.setattr(gpx, "CHUNK_BYTES", 11)
    part = gpx.export_track(repository.database, identity)
    buf = bytearray()
    while True:
        buf.extend(base64.b64decode(part["gzip_base64"]))
        if part["next_offset"] is None:
            break
        part = gpx.export_track(repository.database, identity, part["next_offset"], part["sha256"])
    path = tmp_path / part["filename"]
    path.write_bytes(gzip.decompress(buf))
    assert path.read_bytes() == GPX
    assert hashlib.sha256(GPX).hexdigest() == part["sha256"]
    with pytest.raises(ValueError, match="changed"):
        gpx.export_track(repository.database, identity, 11, "obsolete")
    repository.delete_training(identity, 1, "deleted")
    with pytest.raises(ValueError, match="No cached"):
        gpx.export_track(repository.database, identity)


def test_explicit_crop_refresh(importer, repository, tmp_path, clock):
    from mcp_nutrition_db.garmin_refresh import refresh_one

    sync(importer)
    identity = approve_all(importer, tmp_path)["changes"][0]["training_id"]
    clock.value += timedelta(days=120)

    class API:
        class ActivityDownloadFormat:
            GPX = "gpx"

        def get_activity(self, activity):
            assert activity == "101"
            return {
                "activityId": 101,
                "activityTypeDTO": ACTIVITY["activityType"],
                "summaryDTO": dict(ACTIVITY, calories=500, movingDuration=2400),
                "metadataDTO": {"trimmed": True, "hasPolyline": True},
            }

        def download_activity(self, activity, fmt):
            assert activity == "101" and fmt == "gpx"
            return GPX

    adapter = GarminAdapter(API(), "123")
    result = refresh_one(repository, adapter, identity)
    assert result["before"]["reported_burn_kcal"] == 600
    assert result["after"]["reported_burn_kcal"] == 400
    assert result["after"]["duration_minutes"] == 40
    assert result["gpx_available"]
    assert repository.get_training(identity)["garmin_activity"]["trimmed"]
    assert adapter.requests["listing"] == 0
    with pytest.raises(ValueError, match="linked"):
        refresh_one(repository, GarminAdapter(API(), "another"), identity)
    repository.update_training(identity, 2, "correct", TrainingChanges(reported_burn_kcal=330))
    api = API()
    api.get_activity = lambda activity: dict(ACTIVITY, calories=600, hasPolyline=False)
    conflict = refresh_one(repository, GarminAdapter(api, "123"), identity)
    assert conflict["status"] == "local_override_conflict"
    assert conflict["after"]["reported_burn_kcal"] == 330
    assert not conflict["gpx_available"]


def test_archive_migration_keeps_linked_gpx(tmp_path, clock, monkeypatch):
    from mcp_nutrition_db import migrations
    from mcp_nutrition_db.gpx import encode_track, export_track
    from mcp_nutrition_db.repository import NutritionRepository

    path = tmp_path / "migration.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:7])
        repo = NutritionRepository(path, clock=clock)
        importer = GarminImporter(repo, Provider())
        importer.register()
        importer.validate(VALIDATION)
        facts = normalize("activity", ACTIVITY, VALIDATION)
        with repo.database.connection(write=True) as db:
            importer._stage(db, "activity", facts, "imported")
            training = importer._apply(db, facts, None)
            db.execute(
                "INSERT INTO training_gpx VALUES(?,?,?,?,?,?,NULL)",
                (training["training_id"], "track", *encode_track(GPX), "now"),
            )
    repo = NutritionRepository(path, clock=clock)
    assert export_track(repo.database, activity_id="101")["sha256"] == encode_track(GPX)[2]
    assert export_track(repo.database, training["training_id"])["activity_id"] == "101"
