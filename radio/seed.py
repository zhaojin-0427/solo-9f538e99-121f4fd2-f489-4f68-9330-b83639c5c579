"""Demo data used by the /docs walkthrough and local docker compose.

The dates deliberately cross both US and EU DST transitions of 2026 so the
skip / fall-back behaviour is observable directly from the API:

* US springs forward 2026-03-08 02:00 local (episode 9, skipped) and falls
  back 2026-11-01 02:00 (episode 43, earlier instant);
* EU springs forward 2026-03-29 02:00 local (episode 12, skipped) and falls
  back 2026-10-25 03:00 (episode 42, earlier instant).

It also seeds a same-second pair with microsecond precision on
2026-02-10 (23:00:00Z and 23:00:00.500000Z) so the fractional-second range
filtering, ordering and collision rollback can be tried straight from /docs.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from .db import rebuild_episodes, write_tx
from .scheduling import monday_of, to_iso_z, parse_iso_utc

# Monday of the week containing 2026-01-05.
FIRST_MONDAY = monday_of(date(2026, 1, 5))  # 2026-01-05
NUM_WEEKS = 52


def seed_demo(conn: sqlite3.Connection) -> None:
    with write_tx(conn):
        cur = conn.execute(
            "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
            "VALUES (?, ?, ?, ?)",
            ("Midnight Wave", "America/New_York",
             FIRST_MONDAY.isoformat(), NUM_WEEKS),
        )
        ny_id = cur.lastrowid
        # Sundays 02:30 local.  2026-03-08 (week 9) is inside the spring gap
        # -> skipped; 2026-11-01 (week 43) is the fall-back -> earlier instant.
        conn.execute(
            "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
            "VALUES (?, 1, 7, 2, 30)",
            (ny_id,),
        )
        # From week 45 (after the fall-back) the regular slot moves to
        # Saturdays 21:00, so the week-43 fold episode still uses the 02:30 slot.
        conn.execute(
            "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
            "VALUES (?, 45, 6, 21, 0)",
            (ny_id,),
        )
        # Single-episode override: episode 5 moves to a fixed UTC instant with
        # sub-second precision.  World Music Hour episode 1 is pinned to the
        # same whole second (23:00:00Z vs 23:00:00.500000Z), so /docs shows two
        # episodes one fractional second apart, correctly filtered and ordered.
        conn.execute(
            "INSERT INTO episode_overrides (show_id, episode_no, action, air_utc, note) "
            "VALUES (?, 5, 'reschedule', ?, ?)",
            (ny_id, to_iso_z(parse_iso_utc("2026-02-10T23:00:00.500000Z")),
             "guest live session"),
        )
        # Single-episode suspension; the number is still reserved.
        conn.execute(
            "INSERT INTO episode_overrides (show_id, episode_no, action, note) "
            "VALUES (?, 30, 'cancel', ?)",
            (ny_id, "studio maintenance"),
        )
        rebuild_episodes(conn, ny_id)

        cur = conn.execute(
            "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
            "VALUES (?, ?, ?, ?)",
            ("World Music Hour", "Europe/Berlin",
             FIRST_MONDAY.isoformat(), NUM_WEEKS),
        )
        berlin_id = cur.lastrowid
        # Sundays 02:30 local: gap on 2026-03-29 (week 12),
        # ambiguous on 2026-10-25 (week 42) -> earlier (UTC+2) instant.
        conn.execute(
            "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
            "VALUES (?, 1, 7, 2, 30)",
            (berlin_id,),
        )
        # Episode 1 is pinned to the whole second 23:00:00Z: Midnight Wave
        # episode 5 occupies 23:00:00.500000Z in the same second.  One
        # microsecond apart is allowed; pinning another episode to exactly
        # 23:00:00.500000Z via PUT is rejected with 409.
        conn.execute(
            "INSERT INTO episode_overrides (show_id, episode_no, action, air_utc, note) "
            "VALUES (?, 1, 'reschedule', ?, ?)",
            (berlin_id, to_iso_z(parse_iso_utc("2026-02-10T23:00:00Z")),
             "paired with Midnight Wave in the same UTC second"),
        )
        rebuild_episodes(conn, berlin_id)
