"""
Slippi replay ingest.

Walks a replay folder, parses every .slp it hasn't seen before, and writes one
row per game to SQLite -- flattened to *your* perspective, so the dashboard
queries are trivial ("where opp_char = 'Marth'") instead of self-joins.

Usage:
    python ingest.py                 # incremental: only new files
    python ingest.py --rebuild       # wipe the DB and reparse everything
    python ingest.py --file path.slp # parse one file (used by the watcher later)

Config lives in config.py.
"""

import argparse
import os
import sqlite3
import sys
import traceback
from datetime import datetime, timezone

from peppi_py import read_slippi
from peppi_py.game import EndMethod

from melee_ids import character_name, stage_name
import config

# Melee runs at 60fps and the frame counter starts at -123 (Ready/Go).
FRAMES_PER_SECOND = 60
FRAME_OFFSET = 123


SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    file_path        TEXT PRIMARY KEY,
    file_name        TEXT,

    match_id         TEXT,
    mode             TEXT,
    game_number      INTEGER,
    tiebreaker       INTEGER,

    started_at       TEXT,
    slippi_version   TEXT,
    played_on        TEXT,

    stage_id         INTEGER,
    stage            TEXT,

    my_port          INTEGER,
    my_code          TEXT,
    my_display_name  TEXT,
    my_char_id       INTEGER,
    my_char          TEXT,
    my_costume       INTEGER,

    opp_port         INTEGER,
    opp_code         TEXT,
    opp_display_name TEXT,
    opp_char_id      INTEGER,
    opp_char         TEXT,
    opp_costume      INTEGER,

    result           TEXT,      -- 'win' | 'loss' | 'unknown'
    end_method       TEXT,
    lras_by_me       INTEGER,   -- 1 if you quit out, 0 if they did, NULL otherwise

    duration_frames  INTEGER,
    duration_seconds REAL,

    is_teams         INTEGER,
    player_count     INTEGER,

    ingested_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_games_started  ON games(started_at);
CREATE INDEX IF NOT EXISTS idx_games_mode     ON games(mode);
CREATE INDEX IF NOT EXISTS idx_games_opp_char ON games(opp_char);
CREATE INDEX IF NOT EXISTS idx_games_stage    ON games(stage);
CREATE INDEX IF NOT EXISTS idx_games_match    ON games(match_id);

-- Files that failed to parse, so a corrupt replay doesn't get retried forever
-- and doesn't silently disappear either.
CREATE TABLE IF NOT EXISTS parse_failures (
    file_path   TEXT PRIMARY KEY,
    error       TEXT,
    attempted_at TEXT
);
"""


def connect(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def normalize_code(code):
    """
    Slippi stores connect codes with a FULLWIDTH NUMBER SIGN (U+FF03, '＃'),
    not the ASCII '#' you can type on a keyboard. They look nearly identical
    and never compare equal, so normalize both sides before matching and
    store the ASCII form so SQL queries are writable by hand.
    """
    if not code:
        return ""
    return code.replace("\uff03", "#").strip().upper()


def parse_mode(match_id):
    """'mode.ranked-2024-01-05T...' -> 'ranked'. Offline replays have no match ID."""
    if not match_id:
        return "offline"
    if match_id.startswith("mode."):
        return match_id[len("mode."):].split("-", 1)[0]
    return "unknown"


def extract_row(game, file_path):
    """
    Turn a parsed peppi Game into a flat dict from your perspective.
    Returns None if the game isn't a 1v1 you played in.
    """
    start = game.start
    end = game.end
    meta = game.metadata or {}

    players = [p for p in start.players if p.netplay is not None]
    all_players = list(start.players)

    # Find yourself by connect code. Ports shuffle between games; codes don't.
    my_code = normalize_code(config.MY_CONNECT_CODE)
    me = next(
        (p for p in players if normalize_code(p.netplay.code) == my_code),
        None,
    )
    if me is None:
        return None

    opponents = [p for p in players if p.port != me.port]
    if len(opponents) != 1:
        return None  # doubles, or something odd
    opp = opponents[0]

    # Winner: modern replays record placement per port (0 = 1st).
    # `end` is None when the Game End event never got written -- a Dolphin
    # crash, a killed process, or a file copied while still being written.
    # These stay 'unknown' and drop out of win-rate math rather than
    # silently counting as losses.
    result = "unknown"
    end_method = None
    lras_by_me = None

    if end is not None:
        placements = {pe.port: pe.placement for pe in (end.players or [])}
        my_placement = placements.get(me.port)
        if my_placement is not None and my_placement >= 0:
            result = "win" if my_placement == 0 else "loss"

        end_method = end.method.name if end.method is not None else None

        if end.lras_initiator is not None:
            lras_by_me = 1 if end.lras_initiator == me.port else 0
            # A quit-out has no placements; whoever left takes the loss.
            if result == "unknown" and end.method == EndMethod.NO_CONTEST:
                result = "loss" if lras_by_me else "win"
    else:
        end_method = "NO_END_BLOCK"

    last_frame = meta.get("lastFrame")
    duration_frames = None
    duration_seconds = None
    if isinstance(last_frame, int):
        duration_frames = last_frame + FRAME_OFFSET
        duration_seconds = round(duration_frames / FRAMES_PER_SECOND, 2)

    match = start.match
    version = ".".join(str(n) for n in start.slippi.version)

    return {
        "file_path": os.path.abspath(file_path),
        "file_name": os.path.basename(file_path),
        "match_id": match.id if match else None,
        "mode": parse_mode(match.id if match else None),
        "game_number": match.game if match else None,
        "tiebreaker": match.tiebreaker if match else None,
        "started_at": meta.get("startAt"),
        "slippi_version": version,
        "played_on": meta.get("playedOn"),
        "stage_id": start.stage,
        "stage": stage_name(start.stage),
        "my_port": int(me.port),
        "my_code": normalize_code(me.netplay.code),
        "my_display_name": me.netplay.name,
        "my_char_id": me.character,
        "my_char": character_name(me.character),
        "my_costume": me.costume,
        "opp_port": int(opp.port),
        "opp_code": normalize_code(opp.netplay.code),
        "opp_display_name": opp.netplay.name,
        "opp_char_id": opp.character,
        "opp_char": character_name(opp.character),
        "opp_costume": opp.costume,
        "result": result,
        "end_method": end_method,
        "lras_by_me": lras_by_me,
        "duration_frames": duration_frames,
        "duration_seconds": duration_seconds,
        "is_teams": 1 if start.is_teams else 0,
        "player_count": len(all_players),
        "ingested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def insert_row(conn, row):
    cols = ", ".join(row.keys())
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT OR REPLACE INTO games ({cols}) VALUES ({placeholders})",
        list(row.values()),
    )


def ingest_file(conn, path, verbose=True):
    """Parse and store a single .slp. Returns 'added', 'skipped', or 'failed'."""
    try:
        # skip_frames=True is the whole reason this is fast -- we only need the
        # Game Start and Game End blocks, not 20,000 frames of position data.
        game = read_slippi(str(path), skip_frames=True)
        row = extract_row(game, path)
    except Exception as exc:
        conn.execute(
            "INSERT OR REPLACE INTO parse_failures (file_path, error, attempted_at) VALUES (?, ?, ?)",
            (
                os.path.abspath(path),
                f"{type(exc).__name__}: {exc}",
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        if verbose:
            print(f"  ! failed: {os.path.basename(path)} ({type(exc).__name__}: {exc})")
        return "failed"

    if row is None:
        return "skipped"

    insert_row(conn, row)
    return "added"


def find_replays(root):
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.lower().endswith(".slp"):
                yield os.path.join(dirpath, name)


def known_paths(conn):
    seen = set()
    for table in ("games", "parse_failures"):
        for (p,) in conn.execute(f"SELECT file_path FROM {table}"):
            seen.add(p)
    return seen


def main():
    ap = argparse.ArgumentParser(description="Ingest Slippi replays into SQLite.")
    ap.add_argument("--rebuild", action="store_true", help="wipe and reparse everything")
    ap.add_argument("--file", help="ingest a single .slp file")
    ap.add_argument("--dir", default=config.REPLAY_DIR, help="replay folder to scan")
    args = ap.parse_args()

    if not config.MY_CONNECT_CODE or config.MY_CONNECT_CODE == "ABCD#123":
        sys.exit("Set MY_CONNECT_CODE in config.py to your Slippi code first.")

    conn = connect(config.DB_PATH)

    if args.rebuild:
        conn.executescript("DELETE FROM games; DELETE FROM parse_failures;")
        conn.commit()
        print("Cleared existing data.")

    if args.file:
        outcome = ingest_file(conn, args.file)
        conn.commit()
        print(f"{args.file}: {outcome}")
        return

    if not os.path.isdir(args.dir):
        sys.exit(f"Replay folder not found: {args.dir}")

    seen = set() if args.rebuild else known_paths(conn)
    counts = {"added": 0, "skipped": 0, "failed": 0, "already": 0}

    print(f"Scanning {args.dir} ...")
    for i, path in enumerate(find_replays(args.dir), 1):
        if os.path.abspath(path) in seen:
            counts["already"] += 1
            continue
        counts[ingest_file(conn, path)] += 1
        if i % 200 == 0:
            conn.commit()
            print(f"  ... {i} files scanned")

    conn.commit()

    total = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    print(
        f"\nAdded {counts['added']}, already had {counts['already']}, "
        f"skipped {counts['skipped']} (not your 1v1s), failed {counts['failed']}."
    )
    print(f"Database now holds {total} games at {config.DB_PATH}")

    if total:
        print("\nBy mode:")
        for r in conn.execute(
            "SELECT mode, COUNT(*) n, "
            "SUM(result='win') w, SUM(result='unknown') u "
            "FROM games GROUP BY mode ORDER BY n DESC"
        ):
            print(f"  {r['mode']:<10} {r['n']:>5} games   {r['w'] or 0:>4} wins   {r['u'] or 0:>4} unresolved")

    conn.close()


if __name__ == "__main__":
    main()
