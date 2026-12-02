"""SQLite persistence layer.

Two kinds of tables:

* *source-of-truth* tables (``shows``, ``slot_rules``, ``episode_overrides``)
  hold exactly what editors submit;
* the *materialised* ``episodes`` table is rebuilt transactionally for the
  affected show after every edit.  It stores each episode's resolved status and
  actual UTC instant, so schedule range queries are a single indexed range
  scan -- no per-week expansion from the first week, and no timezone math at
  read time.

Concurrency: WAL mode lets readers keep serving the old table while a writer
validates and installs a new schedule.  A partial unique index on
``air_utc`` makes same-instant collisions impossible to commit; the offending
transaction is rolled back and the old rows remain untouched.

Sub-second precision: ``air_utc`` keeps microseconds as ISO-8601 text (e.g.
``2026-05-01T10:00:00.500000Z``).  Lexicographic text order does not match
real time *inside one second* because a whole-second value ends in ``Z``
while a fractional value has ``.ffffff`` before the ``Z``.  Range queries are
therefore two-stage: an indexed scan positions on whole-second *text prefix*
bounds (a superset of the answer), then the actual half-open UTC filtering
and ordering happen on parsed ``datetime`` values -- see
:func:`schedule_scan_bounds` and :func:`query_schedule`.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

from .scheduling import (
    EpisodeOverride,
    ShowSpec,
    SlotRule,
    build_episodes,
    parse_iso_utc,
    to_iso_z,
)

DEFAULT_DB_PATH = os.environ.get("RADIO_DB_PATH", "/data/radio.db")

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS shows (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    timezone      TEXT NOT NULL,
    first_monday  TEXT NOT NULL,          -- ISO date of the first week's Monday
    num_weeks     INTEGER NOT NULL CHECK (num_weeks > 0)
);

CREATE TABLE IF NOT EXISTS slot_rules (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id           INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    valid_from_week   INTEGER NOT NULL CHECK (valid_from_week >= 1),
    weekday           INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
    hour              INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
    minute            INTEGER NOT NULL CHECK (minute BETWEEN 0 AND 59),
    UNIQUE (show_id, valid_from_week)
);

CREATE TABLE IF NOT EXISTS episode_overrides (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id      INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    episode_no   INTEGER NOT NULL CHECK (episode_no >= 1),
    action       TEXT NOT NULL CHECK (action IN ('reschedule', 'cancel')),
    air_utc      TEXT,                    -- UTC ISO-8601 ('Z' suffix) when rescheduled
    note         TEXT,
    UNIQUE (show_id, episode_no)
);

CREATE TABLE IF NOT EXISTS episodes (
    show_id      INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    episode_no   INTEGER NOT NULL CHECK (episode_no >= 1),
    status       TEXT NOT NULL CHECK (status IN
                     ('scheduled', 'rescheduled', 'cancelled', 'skipped')),
    air_utc      TEXT,                    -- actual broadcast instant; NULL unless on air
    local_date   TEXT,                    -- regular-slot local calendar date
    PRIMARY KEY (show_id, episode_no)
);

-- Only episodes that actually go on air participate in collision detection.
CREATE UNIQUE INDEX IF NOT EXISTS ux_episodes_air_utc
    ON episodes(air_utc) WHERE air_utc IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_episodes_air_utc_range
    ON episodes(air_utc);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DEFAULT_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path: str | None = None, *, seed: bool = False) -> None:
    from . import seed as seed_module

    path = db_path or DEFAULT_DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
        if seed and conn.execute("SELECT COUNT(*) FROM shows").fetchone()[0] == 0:
            seed_module.seed_demo(conn)
    finally:
        conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialize writers; readers are never blocked (WAL)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


class CollisionError(Exception):
    """Raised when two episodes would occupy the same UTC instant."""

    def __init__(self, conflicts: list[sqlite3.Row]):
        self.conflicts = conflicts
        instants = sorted({row["air_utc"] for row in conflicts})
        super().__init__(
            "schedule conflict at UTC instant(s): " + ", ".join(instants)
        )


def _load_show(conn: sqlite3.Connection, show_id: int) -> ShowSpec:
    row = conn.execute(
        "SELECT id, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"show {show_id} not found")
    from datetime import date

    return ShowSpec(
        id=row["id"],
        timezone=row["timezone"],
        first_monday=date.fromisoformat(row["first_monday"]),
        num_weeks=row["num_weeks"],
    )


def _load_rules(conn: sqlite3.Connection, show_id: int) -> list[SlotRule]:
    rows = conn.execute(
        "SELECT valid_from_week, weekday, hour, minute "
        "FROM slot_rules WHERE show_id = ? ORDER BY valid_from_week",
        (show_id,),
    ).fetchall()
    return [SlotRule(r["valid_from_week"], r["weekday"], r["hour"], r["minute"])
            for r in rows]


def _load_overrides(conn: sqlite3.Connection, show_id: int) -> dict[int, EpisodeOverride]:
    rows = conn.execute(
        "SELECT episode_no, action, air_utc FROM episode_overrides "
        "WHERE show_id = ?",
        (show_id,),
    ).fetchall()
    return {
        r["episode_no"]: EpisodeOverride(
            action=r["action"],
            air_utc=parse_iso_utc(r["air_utc"]) if r["air_utc"] else None,
        )
        for r in rows
    }


def rebuild_episodes(conn: sqlite3.Connection, show_id: int) -> None:
    """Re-materialise a show's episodes and detect same-instant collisions.

    Runs inside the caller's open transaction.  Any IntegrityError or
    pre-detected conflict rolls the whole transaction back, leaving the old
    materialised table in place.
    """
    show = _load_show(conn, show_id)
    rules = _load_rules(conn, show_id)
    overrides = _load_overrides(conn, show_id)
    episodes = build_episodes(show, rules, overrides)

    # Explicit pre-check so the API can return a descriptive 409.  The partial
    # unique index remains the hard guarantee against races.  Duplicates can be
    # cross-show (an existing row of another show) or within the rebuilt show
    # itself (e.g. two rescheduled episodes pinned to one instant).
    on_air = [e for e in episodes if e.air_utc is not None]
    first_seen: dict[str, int] = {}
    conflicts: list[dict] = []
    for episode in on_air:
        ts = to_iso_z(episode.air_utc)
        if ts in first_seen:
            conflicts.append({
                "show_id": show_id, "episode_no": episode.episode_no,
                "status": episode.status, "air_utc": ts,
            })
        else:
            first_seen[ts] = episode.episode_no
    instants = list(first_seen.keys())
    if instants:
        placeholders = ",".join("?" for _ in instants)
        conflicts.extend(
            dict(row) for row in conn.execute(
                f"SELECT show_id, episode_no, status, air_utc FROM episodes "
                f"WHERE air_utc IN ({placeholders}) AND show_id <> ?",
                (*instants, show_id),
            ).fetchall()
        )
    if conflicts:
        raise CollisionError(conflicts)

    conn.execute("DELETE FROM episodes WHERE show_id = ?", (show_id,))
    conn.executemany(
        "INSERT INTO episodes (show_id, episode_no, status, air_utc, local_date) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (
                show_id,
                e.episode_no,
                e.status,
                to_iso_z(e.air_utc) if e.air_utc else None,
                e.local_date.isoformat() if e.local_date else None,
            )
            for e in episodes
        ],
    )


# --------------------------------------------------------------------------- #
# Schedule range query: indexed coarse scan + exact UTC filtering/sorting
# --------------------------------------------------------------------------- #

def schedule_scan_bounds(start: datetime, end: datetime) -> tuple[str, str]:
    """Build whole-second text-prefix bounds for the indexed coarse scan.

    ``air_utc`` is stored as ISO-8601 text ending in ``Z``; every instant in
    the half-open UTC window ``[start, end)`` -- including fractional-second
    ones -- has a stored value whose text lies inside the half-open prefix
    window ``[start_second_prefix, (end_second + 1s)_prefix)``:

    * any instant >= ``start`` belongs to ``start``'s second or later, so its
      text is >= that second's 19-char prefix (e.g. ``2026-05-01T10:00:00``);
    * any instant <  ``end`` belongs to ``end``'s second at the latest, so its
      text is strictly < the next second's prefix.

    The bounds are deliberately a superset: the exact microsecond-accurate
    half-open predicate is applied afterwards on parsed datetimes.  Both
    bounds are plain prefix strings (no trailing ``Z``), which keeps the
    lexicographic comparison correct whether or not a value carries
    fractional seconds.
    """
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    lower = start_utc.replace(microsecond=0, tzinfo=None).isoformat(
        timespec="seconds"
    )
    upper_second = (end_utc + timedelta(seconds=1)).replace(
        microsecond=0, tzinfo=None
    )
    upper = upper_second.isoformat(timespec="seconds")
    return lower, upper


def query_schedule(
    conn: sqlite3.Connection, start: datetime, end: datetime
) -> list[sqlite3.Row]:
    """Return on-air episodes in the half-open UTC range ``[start, end)``.

    Stage 1 locates candidates with one indexed range scan on an
    ``air_utc`` index (``ix_episodes_air_utc_range`` or the partial unique
    ``ux_episodes_air_utc`` -- SQLite picks either) using whole-second
    text-prefix bounds; stage 2 parses each candidate's stored text back into
    a UTC ``datetime`` and applies the exact half-open predicate plus
    chronological ordering in Python, so microsecond precision is preserved
    and the string-comparison ambiguity between ``...:00Z`` and
    ``...:00.500000Z`` cannot drop or reorder an episode.  The whole query
    runs on one connection, so it reads a single committed snapshot even
    while a writer transaction is open.
    """
    lower, upper = schedule_scan_bounds(start, end)
    rows = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, "
        "       e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.air_utc >= ? AND e.air_utc < ?",
        (lower, upper),
    ).fetchall()

    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    in_range: list[tuple[datetime, sqlite3.Row]] = []
    for row in rows:
        air_utc = parse_iso_utc(row["air_utc"])
        if start_utc <= air_utc < end_utc:
            in_range.append((air_utc, row))
    in_range.sort(key=lambda item: (item[0], item[1]["show_id"],
                                    item[1]["episode_no"]))
    return [row for _, row in in_range]
