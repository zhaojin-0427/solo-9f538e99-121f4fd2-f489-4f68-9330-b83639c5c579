"""FastAPI application: editor endpoints and the UTC schedule query."""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import db
from .db import CollisionError, connect, query_schedule, rebuild_episodes, write_tx
from .schemas import (
    EpisodeOut,
    OverrideUpsert,
    ScheduleRow,
    ShowCreate,
    ShowOut,
    SlotRuleOut,
    SlotUpdate,
)
from .scheduling import (
    get_timezone,
    monday_of,
    parse_iso_utc,
    to_iso_z,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    import os

    db.init_db(seed=os.environ.get("RADIO_SEED", "0") == "1")
    yield


app = FastAPI(
    title="社区电台周播节目单 API",
    description=(
        "Manage weekly radio shows with IANA timezones, DST-aware scheduling "
        "(gap -> skip, fold -> earlier instant), per-episode overrides and "
        "transactional same-instant collision rejection.\n\n"
        "`GET /schedule` keeps **microsecond precision** on a half-open UTC "
        "range `[start, end)`: it positions rows with one indexed range scan "
        "on whole-second text-prefix bounds, then filters and sorts on the "
        "parsed UTC instants, so a whole-second episode (e.g. "
        "`2026-02-10T23:00:00Z`) and a fractional-second one "
        "(`2026-02-10T23:00:00.500000Z`) coexist in the same second without "
        "being missed or reordered.\n\n"
        "Demo flow in **Try it out** (seed data already contains that "
        "same-second pair):\n"
        "1. `GET /schedule` with start `2026-02-10T23:00:00Z`, end "
        "`2026-02-10T23:00:01Z` -> both rows, whole second first.\n"
        "2. Move the end to `2026-02-10T23:00:00.500000Z` -> the fractional "
        "row disappears (exclusive end).\n"
        "3. `PUT /shows/1/episodes/6` with `air_utc` "
        "`2026-02-10T23:00:00.500000Z` -> **409 collision**, whole edit rolled "
        "back; one microsecond away (`.500001Z`) is accepted."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def get_conn() -> sqlite3.Connection:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Health / docs
# --------------------------------------------------------------------------- #

@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["meta"])
def health(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, str]:
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    return {"status": "ok", "journal_mode": str(mode).lower()}


# --------------------------------------------------------------------------- #
# Shows
# --------------------------------------------------------------------------- #

@app.post("/shows", response_model=ShowOut, status_code=201, tags=["shows"])
def create_show(payload: ShowCreate,
                conn: sqlite3.Connection = Depends(get_conn)) -> ShowOut:
    try:
        get_timezone(payload.timezone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    first_monday = monday_of(payload.first_week_start)
    try:
        with write_tx(conn):
            cur = conn.execute(
                "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
                "VALUES (?, ?, ?, ?)",
                (payload.name, payload.timezone,
                 first_monday.isoformat(), payload.num_weeks),
            )
            show_id = cur.lastrowid
            conn.execute(
                "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
                "VALUES (?, 1, ?, ?, ?)",
                (show_id, payload.weekday_number, payload.hour, payload.minute),
            )
            rebuild_episodes(conn, show_id)
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)
    return _get_show(conn, show_id)


@app.get("/shows", response_model=list[ShowOut], tags=["shows"])
def list_shows(conn: sqlite3.Connection = Depends(get_conn)) -> list[ShowOut]:
    rows = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows ORDER BY id"
    ).fetchall()
    return [ShowOut(**dict(row)) for row in rows]


@app.get("/shows/{show_id}", response_model=ShowOut, tags=["shows"])
def get_show(show_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> ShowOut:
    return _get_show(conn, show_id)


def _get_show(conn: sqlite3.Connection, show_id: int) -> ShowOut:
    row = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"show {show_id} not found")
    return ShowOut(**dict(row))


# --------------------------------------------------------------------------- #
# Regular slot changes (from a given week onward)
# --------------------------------------------------------------------------- #

@app.put("/shows/{show_id}/slot", response_model=list[SlotRuleOut],
         tags=["editor: regular slot"])
def update_slot(show_id: int, payload: SlotUpdate,
                conn: sqlite3.Connection = Depends(get_conn)) -> list[SlotRuleOut]:
    _ensure_show(conn, show_id)
    if payload.valid_from_week < 1:
        raise HTTPException(422, "valid_from_week must be >= 1")
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (show_id, valid_from_week) DO UPDATE SET "
                "weekday = excluded.weekday, hour = excluded.hour, minute = excluded.minute",
                (show_id, payload.valid_from_week,
                 payload.weekday_number, payload.hour, payload.minute),
            )
            try:
                rebuild_episodes(conn, show_id)
            except CollisionError as exc:
                raise HTTPException(status_code=409, detail=_conflict_detail(exc))
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)
    return list_slot_rules(show_id, conn)


@app.get("/shows/{show_id}/slot-rules", response_model=list[SlotRuleOut],
         tags=["editor: regular slot"])
def list_slot_rules(show_id: int,
                    conn: sqlite3.Connection = Depends(get_conn)) -> list[SlotRuleOut]:
    _ensure_show(conn, show_id)
    rows = conn.execute(
        "SELECT valid_from_week, weekday, hour, minute FROM slot_rules "
        "WHERE show_id = ? ORDER BY valid_from_week",
        (show_id,),
    ).fetchall()
    return [SlotRuleOut(**dict(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Per-episode overrides (fixed UTC instant or suspension); number never changes
# --------------------------------------------------------------------------- #

@app.put("/shows/{show_id}/episodes/{episode_no}", response_model=EpisodeOut,
         tags=["editor: single episode"])
def upsert_override(show_id: int, episode_no: int, payload: OverrideUpsert,
                    conn: sqlite3.Connection = Depends(get_conn)) -> EpisodeOut:
    show = _ensure_show(conn, show_id)
    if not 1 <= episode_no <= show.num_weeks:
        raise HTTPException(
            422,
            f"episode_no {episode_no} out of range 1..{show.num_weeks}",
        )
    if payload.action == "reschedule" and payload.air_utc is None:
        raise HTTPException(422, "air_utc is required when action is 'reschedule'")

    try:
        with write_tx(conn):
            if payload.action == "clear":
                conn.execute(
                    "DELETE FROM episode_overrides WHERE show_id = ? AND episode_no = ?",
                    (show_id, episode_no),
                )
            else:
                air_utc = (
                    to_iso_z(payload.air_utc) if payload.air_utc is not None else None
                )
                conn.execute(
                    "INSERT INTO episode_overrides (show_id, episode_no, action, air_utc, note) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (show_id, episode_no) DO UPDATE SET "
                    "action = excluded.action, air_utc = excluded.air_utc, "
                    "note = excluded.note",
                    (show_id, episode_no, payload.action, air_utc, payload.note),
                )
            try:
                rebuild_episodes(conn, show_id)
            except CollisionError as exc:
                raise HTTPException(status_code=409, detail=_conflict_detail(exc))
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)

    row = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.show_id = ? AND e.episode_no = ?",
        (show_id, episode_no),
    ).fetchone()
    return EpisodeOut(**_with_utc(row))


@app.get("/shows/{show_id}/episodes", response_model=list[EpisodeOut],
         tags=["editor: single episode"])
def list_episodes(show_id: int,
                  conn: sqlite3.Connection = Depends(get_conn)) -> list[EpisodeOut]:
    _ensure_show(conn, show_id)
    rows = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.show_id = ? ORDER BY e.episode_no",
        (show_id,),
    ).fetchall()
    return [EpisodeOut(**_with_utc(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Schedule query: half-open UTC range [start, end)
#
# Stage 1: one indexed range scan on the materialised episodes table, using
# whole-second text-prefix bounds (a superset of the answer).  Stage 2: the
# stored ISO text is parsed back into UTC datetimes and the exact
# microsecond-accurate half-open predicate and chronological ordering are
# applied in Python.  Comparing parsed datetimes -- never raw strings -- is
# what lets a whole-second episode (``...:00Z``) and a fractional-second one
# (``...:00.500000Z``) coexist in the same second without being missed or
# reordered.  The single-statement scan reads one committed snapshot.
# --------------------------------------------------------------------------- #

@app.get("/schedule", response_model=list[ScheduleRow], tags=["schedule"])
def get_schedule(
    start: datetime = Query(
        description="Range start (inclusive), timezone-aware; microsecond precision"
    ),
    end: datetime = Query(
        description="Range end (exclusive), timezone-aware; microsecond precision"
    ),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[ScheduleRow]:
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(422, "start and end must be timezone-aware ISO-8601 datetimes")
    if not end > start:
        raise HTTPException(422, "end must be strictly after start")
    rows = query_schedule(conn, start, end)
    return [ScheduleRow(**_with_utc(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _ensure_show(conn: sqlite3.Connection, show_id: int):
    row = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"show {show_id} not found")
    from .scheduling import ShowSpec
    from datetime import date as date_type

    return ShowSpec(
        id=row["id"], timezone=row["timezone"],
        first_monday=date_type.fromisoformat(row["first_monday"]),
        num_weeks=row["num_weeks"],
    )


def _with_utc(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    if data.get("air_utc"):
        data["air_utc"] = parse_iso_utc(data["air_utc"])
    return data


def _conflict_detail(exc: CollisionError) -> dict[str, Any]:
    return {
        "error": "collision",
        "message": str(exc),
        "conflicts": [dict(row) for row in exc.conflicts],
    }


def _raise_integrity(exc: sqlite3.IntegrityError) -> None:
    message = str(exc)
    if "ux_episodes_air_utc" in message:
        raise HTTPException(status_code=409,
                            detail="collision: another episode already occupies that UTC instant")
    if "UNIQUE" in message and "shows.name" in message:
        raise HTTPException(status_code=409, detail="a show with that name already exists")
    raise HTTPException(status_code=409, detail=message)
