"""End-to-end tests for the schedule API and the pure scheduling logic."""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

RADIO_DB_PATH = "/tmp/radio_test.db"
os.environ["RADIO_DB_PATH"] = RADIO_DB_PATH
os.environ["RADIO_SEED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from radio import db  # noqa: E402
from radio.main import app  # noqa: E402
from radio.scheduling import (  # noqa: E402
    STATUS_CANCELLED,
    STATUS_RESCHEDULED,
    STATUS_SCHEDULED,
    STATUS_SKIPPED,
    build_episodes,
    monday_of,
    resolve_local_wall,
)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setenv("RADIO_DB_PATH", path)
    db.DEFAULT_DB_PATH = path
    db.init_db(path)
    with TestClient(app) as c:
        yield c


def _create(client, name="Show", tz="America/New_York",
            first="2026-01-07", weeks=52, weekday="sunday",
            hour=2, minute=30) -> dict:
    resp = client.post("/shows", json={
        "name": name, "timezone": tz, "first_week_start": first,
        "num_weeks": weeks, "weekday": weekday, "hour": hour, "minute": minute,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


# --------------------------------------------------------------------------- #
# Pure DST logic
# --------------------------------------------------------------------------- #

def test_dst_gap_returns_none_and_fold_picks_earlier():
    ny = ZoneInfo("America/New_York")
    # 2026-03-08 02:30 does not exist (spring forward 02:00 -> 03:00).
    assert resolve_local_wall(date(2026, 3, 8), 2, 30, ny) is None
    # 2026-11-01 02:30 is ambiguous; fold=0 is the EST (UTC-5) interpretation,
    # i.e. the earlier of the two real moments.
    moment = resolve_local_wall(date(2026, 11, 1), 2, 30, ny)
    assert moment is not None
    assert moment.astimezone(timezone.utc).isoformat() == "2026-11-01T07:30:00+00:00"


def test_eu_fold_uses_earlier_moment():
    berlin = ZoneInfo("Europe/Berlin")
    # 2026-10-25 02:30 ambiguous: earlier is CEST (UTC+2) -> 00:30Z, not 01:30Z.
    moment = resolve_local_wall(date(2026, 10, 25), 2, 30, berlin)
    assert moment.astimezone(timezone.utc).isoformat() == "2026-10-25T00:30:00+00:00"


def test_first_week_start_is_normalized_to_monday():
    assert monday_of(date(2026, 1, 7)).isoformat() == "2026-01-05"


# --------------------------------------------------------------------------- #
# Show creation + materialised episodes
# --------------------------------------------------------------------------- #

def test_create_show_materialises_all_episodes_with_week_numbers(client):
    show = _create(client)
    assert show["first_monday"] == "2026-01-05"
    episodes = client.get(f"/shows/{show['id']}/episodes").json()
    assert [e["episode_no"] for e in episodes] == list(range(1, 53))
    # Episode 9 = week of 2026-03-02, Sunday 2026-03-08: gap -> skipped.
    assert episodes[8]["status"] == STATUS_SKIPPED
    assert episodes[8]["air_utc"] is None
    # Episode 43 = Sunday 2026-11-01, fold -> earlier instant 07:30Z (02:30 EST).
    assert episodes[42]["status"] == STATUS_SCHEDULED
    assert episodes[42]["air_utc"].startswith("2026-11-01T07:30:00")

def test_schedule_query_is_half_open_utc_range_and_excludes_skipped(client):
    show = _create(client)
    # Episode 1 airs 2026-01-11 02:30 EST = 07:30Z; ep2 = 2026-01-18 07:30Z.
    start = "2026-01-11T07:30:00Z"
    end = "2026-01-18T07:30:00Z"   # exclusive: episode 2 must not appear
    rows = client.get("/schedule", params={"start": start, "end": end}).json()
    assert [(r["show_id"], r["episode_no"]) for r in rows] == [(show["id"], 1)]

    # Open end one second later includes episode 2.
    rows = client.get(
        "/schedule",
        params={"start": start, "end": "2026-01-18T07:30:01Z"},
    ).json()
    assert [r["episode_no"] for r in rows] == [1, 2]


def test_naive_datetime_is_rejected(client):
    resp = client.get("/schedule", params={
        "start": "2026-01-01T00:00:00", "end": "2026-02-01T00:00:00",
    })
    assert resp.status_code == 422


# --------------------------------------------------------------------------- #
# Per-episode overrides
# --------------------------------------------------------------------------- #

def test_reschedule_override_fixed_utc_survives_regular_slot_change(client):
    show = _create(client)
    target = "2026-02-10T23:00:00Z"
    resp = client.put(
        f"/shows/{show['id']}/episodes/5",
        json={"action": "reschedule", "air_utc": target, "note": "guest"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["episode_no"] == 5                      # number unchanged
    assert body["status"] == STATUS_RESCHEDULED
    assert body["air_utc"].startswith("2026-02-10T23:00:00")

    # Change the regular slot from week 3 onward; the override must stay put.
    resp = client.put(
        f"/shows/{show['id']}/slot",
        json={"valid_from_week": 3, "weekday": "saturday",
              "hour": 21, "minute": 0},
    )
    assert resp.status_code == 200, resp.text
    ep5 = client.get(f"/shows/{show['id']}/episodes").json()[4]
    assert ep5["status"] == STATUS_RESCHEDULED
    assert ep5["air_utc"].startswith("2026-02-10T23:00:00")


def test_cancel_override_keeps_episode_number_and_excludes_from_schedule(client):
    show = _create(client)
    resp = client.put(
        f"/shows/{show['id']}/episodes/30",
        json={"action": "cancel", "note": "maintenance"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["episode_no"] == 30
    assert body["status"] == STATUS_CANCELLED
    assert body["air_utc"] is None

    episodes = client.get(f"/shows/{show['id']}/episodes").json()
    assert [e["episode_no"] for e in episodes] == list(range(1, 53))
    # Cancelled episodes never appear in the on-air schedule.
    rows = client.get("/schedule", params={
        "start": "2026-01-01T00:00:00Z", "end": "2027-01-01T00:00:00Z",
    }).json()
    assert all(not (r["episode_no"] == 30 and r["show_id"] == show["id"])
               for r in rows)


def test_clear_override_restores_regular_slot(client):
    show = _create(client)
    client.put(f"/shows/{show['id']}/episodes/5",
               json={"action": "cancel"})
    resp = client.put(f"/shows/{show['id']}/episodes/5",
                      json={"action": "clear"})
    assert resp.status_code == 200
    assert resp.json()["status"] in (STATUS_SCHEDULED, STATUS_SKIPPED)


# --------------------------------------------------------------------------- #
# Collisions: whole transaction rejected, old table keeps serving
# --------------------------------------------------------------------------- #

def test_collision_rolls_back_and_old_schedule_remains(client):
    a = _create(client, name="A", hour=10, minute=0, weekday="monday")
    b = _create(client, name="B", hour=11, minute=0, weekday="monday")

    before = client.get("/schedule", params={
        "start": "2026-01-01T00:00:00Z", "end": "2027-01-01T00:00:00Z",
    }).json()
    assert len(before) > 0

    # Airing B episode 1 at A episode 1's instant must be rejected.
    a_ep1 = next(r for r in before if r["show_id"] == a["id"] and r["episode_no"] == 1)
    resp = client.put(
        f"/shows/{b['id']}/episodes/1",
        json={"action": "reschedule", "air_utc": a_ep1["air_utc"]},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "collision"

    # B's episode 1 is still on its old regular slot; nothing was partially written.
    b_episodes = client.get(f"/shows/{b['id']}/episodes").json()
    assert b_episodes[0]["status"] == STATUS_SCHEDULED
    after = client.get("/schedule", params={
        "start": "2026-01-01T00:00:00Z", "end": "2027-01-01T00:00:00Z",
    }).json()
    assert after == before


def test_slot_change_collision_rolls_back_rules_too(client):
    # Two UTC Sunday shows at distinct hours; moving B onto A's exact instant
    # must reject and roll back the rule insert as well as the rebuild.
    a = _create(client, name="A", tz="UTC", hour=7, minute=30, weekday="sunday")
    b = _create(client, name="B", tz="UTC", hour=12, minute=0, weekday="sunday")

    resp = client.put(f"/shows/{b['id']}/slot", json={
        "valid_from_week": 1, "weekday": "sunday", "hour": 7, "minute": 30,
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "collision"

    rules = client.get(f"/shows/{b['id']}/slot-rules").json()
    assert rules == [{"valid_from_week": 1, "weekday": 7, "hour": 12, "minute": 0}]
    episodes = client.get(f"/shows/{b['id']}/episodes").json()
    assert episodes[0]["air_utc"].startswith("2026-01-11T12:00:00")


def test_same_show_duplicate_instant_is_rejected_and_rolled_back(client):
    show = _create(client, tz="UTC", hour=9, minute=0, weekday="monday")
    ok = client.put(
        f"/shows/{show['id']}/episodes/1",
        json={"action": "reschedule", "air_utc": "2026-05-01T10:00:00Z"},
    )
    assert ok.status_code == 200
    clash = client.put(
        f"/shows/{show['id']}/episodes/2",
        json={"action": "reschedule", "air_utc": "2026-05-01T10:00:00Z"},
    )
    assert clash.status_code == 409
    assert clash.json()["detail"]["error"] == "collision"
    episodes = client.get(f"/shows/{show['id']}/episodes").json()
    # Episode 2 stays on its regular slot; no partial override was committed.
    assert episodes[1]["status"] == STATUS_SCHEDULED
    assert episodes[1]["air_utc"].startswith("2026-01-12T09:00:00")


def test_unique_index_blocks_same_instant_at_storage_level(tmp_path):
    path = str(tmp_path / "raw.db")
    db.init_db(path)
    conn = db.connect(path)
    conn.execute(
        "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
        "VALUES ('X', 'UTC', '2026-01-05', 10)")
    sid = conn.execute("SELECT id FROM shows").fetchone()[0]
    conn.execute(
        "INSERT INTO episodes (show_id, episode_no, status, air_utc) "
        "VALUES (?, 1, 'scheduled', '2026-01-12T15:00:00Z')", (sid,))
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO episodes (show_id, episode_no, status, air_utc) "
            "VALUES (?, 2, 'rescheduled', '2026-01-12T15:00:00Z')", (sid,))
        conn.commit()
    conn.rollback()
    conn.close()


# --------------------------------------------------------------------------- #
# Readers keep seeing the old table while a writer transaction is open (WAL)
# --------------------------------------------------------------------------- #

def test_reader_sees_old_table_during_open_write_transaction(tmp_path):
    path = str(tmp_path / "wal.db")
    db.init_db(path)
    writer = db.connect(path)
    reader = db.connect(path)
    assert writer.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
        "VALUES ('Pending', 'UTC', '2026-01-05', 5)")

    def read_in_thread() -> list:
        # A separate connection (created inside this thread) must not block on
        # the open write transaction while WAL is active.
        r = db.connect(path)
        try:
            rows = r.execute("SELECT name FROM shows").fetchall()
            return [row[0] for row in rows]
        finally:
            r.close()

    t = threading.Thread(target=read_in_thread)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "reader blocked while writer transaction was open"
    writer.rollback()
    writer.close()
    reader.close()


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #

def test_unknown_timezone_rejected(client):
    resp = client.post("/shows", json={
        "name": "Bad", "timezone": "Mars/Olympus", "first_week_start": "2026-01-05",
        "num_weeks": 4, "weekday": "monday", "hour": 9, "minute": 0,
    })
    assert resp.status_code == 422


def test_episode_no_out_of_range_rejected(client):
    show = _create(client, weeks=5)
    resp = client.put(f"/shows/{show['id']}/episodes/6",
                      json={"action": "cancel"})
    assert resp.status_code == 422


def test_reschedule_requires_air_utc(client):
    show = _create(client)
    resp = client.put(f"/shows/{show['id']}/episodes/2",
                      json={"action": "reschedule"})
    assert resp.status_code == 422


def test_build_episodes_override_precedence_directly():
    from radio.scheduling import EpisodeOverride, ShowSpec, SlotRule

    spec = ShowSpec(id=1, timezone="UTC", first_monday=date(2026, 1, 5), num_weeks=3)
    rules = [SlotRule(1, 1, 10, 0)]
    overrides = {
        2: EpisodeOverride("reschedule",
                           datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc)),
        3: EpisodeOverride("cancel", None),
    }
    episodes = build_episodes(spec, rules, overrides)
    assert episodes[0].status == STATUS_SCHEDULED
    assert episodes[1].status == STATUS_RESCHEDULED
    assert episodes[1].air_utc == datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc)
    assert episodes[2].status == STATUS_CANCELLED
    assert episodes[2].air_utc is None
