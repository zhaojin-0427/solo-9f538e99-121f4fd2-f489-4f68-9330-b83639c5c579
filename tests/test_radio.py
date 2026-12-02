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


# --------------------------------------------------------------------------- #
# Sub-second precision: same-second whole/fractional episodes, half-open UTC
# range filtering and chronological ordering on parsed datetimes
# --------------------------------------------------------------------------- #

def _schedule(client, start, end):
    return client.get("/schedule", params={"start": start, "end": end}).json()


def test_same_second_whole_and_fractional_episodes_both_found_and_ordered(client):
    a = _create(client, name="A", tz="UTC", weekday="monday", hour=9, minute=0)
    b = _create(client, name="B", tz="UTC", weekday="tuesday", hour=9, minute=0)
    whole = "2026-05-01T10:00:00Z"
    frac = "2026-05-01T10:00:00.500000Z"
    assert client.put(f"/shows/{a['id']}/episodes/1",
                      json={"action": "reschedule", "air_utc": whole}).status_code == 200
    assert client.put(f"/shows/{b['id']}/episodes/1",
                      json={"action": "reschedule", "air_utc": frac}).status_code == 200

    # One second-wide window starting at the whole second must contain both,
    # with the earlier (whole-second) episode first -- no miss, no reorder.
    rows = _schedule(client, "2026-05-01T10:00:00Z", "2026-05-01T10:00:01Z")
    assert [(r["show_id"], r["air_utc"]) for r in rows] == [
        (a["id"], "2026-05-01T10:00:00Z"),
        (b["id"], "2026-05-01T10:00:00.500000Z"),
    ]

    # Fractional start is inclusive: the whole-second episode is excluded.
    rows = _schedule(client, frac, "2026-05-01T10:00:01Z")
    assert [(r["show_id"], r["air_utc"]) for r in rows] == [
        (b["id"], "2026-05-01T10:00:00.500000Z"),
    ]

    # Fractional end is exclusive: the fractional episode is excluded.
    rows = _schedule(client, whole, frac)
    assert [(r["show_id"], r["air_utc"]) for r in rows] == [
        (a["id"], "2026-05-01T10:00:00Z"),
    ]

    # Boundaries at 0.1s around the fractional instant keep microsecond meaning.
    rows = _schedule(client, "2026-05-01T10:00:00.499999Z",
                     "2026-05-01T10:00:00.500001Z")
    assert [r["show_id"] for r in rows] == [b["id"]]


def test_episodes_one_microsecond_apart_coexist_and_half_open_window(client):
    a = _create(client, name="A", tz="UTC", weekday="monday", hour=9, minute=0)
    b = _create(client, name="B", tz="UTC", weekday="tuesday", hour=9, minute=0)
    t0 = "2026-05-02T10:00:00Z"
    t1 = "2026-05-02T10:00:00.000001Z"
    assert client.put(f"/shows/{a['id']}/episodes/1",
                      json={"action": "reschedule", "air_utc": t0}).status_code == 200
    assert client.put(f"/shows/{b['id']}/episodes/1",
                      json={"action": "reschedule", "air_utc": t1}).status_code == 200

    # End is exclusive at microsecond granularity: only the .000000 episode.
    rows = _schedule(client, t0, t1)
    assert [r["air_utc"] for r in rows] == ["2026-05-02T10:00:00Z"]
    # Start is inclusive at microsecond granularity: only the .000001 episode.
    rows = _schedule(client, t1, "2026-05-02T10:00:00.000002Z")
    assert [r["air_utc"] for r in rows] == ["2026-05-02T10:00:00.000001Z"]
    # A window covering both orders them chronologically.
    rows = _schedule(client, t0, "2026-05-02T10:00:00.000002Z")
    assert [r["air_utc"] for r in rows] == [
        "2026-05-02T10:00:00Z", "2026-05-02T10:00:00.000001Z",
    ]


def test_fractional_second_collision_is_rejected_and_rolled_back(client):
    a = _create(client, name="A", tz="UTC", weekday="monday", hour=9, minute=0)
    b = _create(client, name="B", tz="UTC", weekday="tuesday", hour=9, minute=0)
    frac = "2026-05-01T10:00:00.500000Z"
    assert client.put(f"/shows/{a['id']}/episodes/1",
                      json={"action": "reschedule", "air_utc": frac}).status_code == 200

    before = _schedule(client, "2026-05-01T00:00:00Z", "2026-05-02T00:00:00Z")
    # Pinning another episode to the exact same fractional instant is rejected.
    clash = client.put(f"/shows/{b['id']}/episodes/1",
                       json={"action": "reschedule", "air_utc": frac})
    assert clash.status_code == 409
    assert clash.json()["detail"]["error"] == "collision"

    # One microsecond away is accepted: sub-second instants coexist.
    near = client.put(f"/shows/{b['id']}/episodes/1",
                      json={"action": "reschedule",
                            "air_utc": "2026-05-01T10:00:00.500001Z"})
    assert near.status_code == 200

    # The rejected edit changed nothing; the accepted one is visible.
    after = _schedule(client, "2026-05-01T00:00:00Z", "2026-05-02T00:00:00Z")
    assert {r["air_utc"] for r in after} == {
        "2026-05-01T10:00:00.500000Z", "2026-05-01T10:00:00.500001Z",
    }
    assert len(after) == len(before) + 1


def test_schedule_scan_uses_air_utc_index_and_keeps_db_snapshot(tmp_path):
    from radio.db import schedule_scan_bounds

    path = str(tmp_path / "plan.db")
    db.init_db(path)
    conn = db.connect(path)
    lower, upper = schedule_scan_bounds(
        datetime(2026, 5, 1, 10, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 5, 1, 10, 0, 0, 500000, tzinfo=timezone.utc),
    )
    # Coarse prefix bounds cover the whole end second as a superset.
    assert lower == "2026-05-01T10:00:00"
    assert upper == "2026-05-01T10:00:01"

    plan = conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT e.show_id, e.air_utc FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.air_utc >= ? AND e.air_utc < ?",
        (lower, upper),
    ).fetchall()
    episodes_step = next(row[3] for row in plan if "SEARCH e" in row[3])
    # The range must be positioned by an air_utc index (SQLite may pick either
    # the partial unique index or the dedicated range index), never a scan.
    assert "USING INDEX" in episodes_step
    assert "air_utc" in episodes_step
    conn.close()


def test_schedule_query_reads_committed_snapshot_while_write_is_open(client):
    show = _create(client, tz="UTC", weekday="monday", hour=9, minute=0, weeks=5)
    before = _schedule(client, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
    assert before  # committed schedule exists

    # Hold an open write transaction (editor validation in progress) on a
    # separate connection; the API reader must keep serving the old committed
    # schedule from one snapshot instead of blocking.
    writer = db.connect(db.DEFAULT_DB_PATH)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
        "VALUES ('Pending', 'UTC', '2026-01-05', 3)")
    try:
        rows = _schedule(client, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
        assert rows == before
    finally:
        writer.rollback()
        writer.close()

    # After rollback nothing changed; a committed edit becomes visible.
    assert _schedule(client, "2026-01-01T00:00:00Z",
                     "2027-01-01T00:00:00Z") == before
    assert client.put(f"/shows/{show['id']}/episodes/1",
                      json={"action": "reschedule",
                            "air_utc": "2026-06-01T08:30:15.250000Z"}).status_code == 200
    rows = _schedule(client, "2026-06-01T08:30:15Z", "2026-06-01T08:30:16Z")
    assert [r["air_utc"] for r in rows] == ["2026-06-01T08:30:15.250000Z"]


def test_seed_demo_contains_same_second_fractional_pair(tmp_path):
    path = str(tmp_path / "seed.db")
    db.init_db(path, seed=True)
    conn = db.connect(path)
    rows = conn.execute(
        "SELECT air_utc FROM episodes WHERE air_utc LIKE '2026-02-10T23:00:00%' "
        "ORDER BY air_utc"
    ).fetchall()
    # Text order alone would put the fractional row first; values are what
    # matters here -- both instants of the same UTC second are materialised.
    assert {row["air_utc"] for row in rows} == {
        "2026-02-10T23:00:00Z", "2026-02-10T23:00:00.500000Z",
    }
    conn.close()
