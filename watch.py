"""
Live replay watcher.

Watches REPLAY_DIR for new .slp files and ingests each one into slippi.db the
moment it's finished, so the dashboard stays current without a manual
`python ingest.py`.

The tricky part is *when* to parse. Dolphin writes a replay incrementally --
the file grows for the whole length of the game and the Game End block only
lands when the match actually ends. Parsing too early hits a truncated file
(no End block, or a half-written frame) and peppi throws. So instead of parsing
on the filesystem event, we debounce: a file is only handed to the ingester once
its size has stopped changing for DEBOUNCE_SECONDS. That naturally lines up with
"the game just ended."

Run:
    python watch.py

Ctrl-C to stop. Existing files are left alone (run `python ingest.py` once for
the back-catalog); this only reacts to files created/changed while it's running.
"""

import os
import threading
import time
from datetime import datetime

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import config
import ingest

# A replay is parsed once its size has held steady this long. Two seconds is
# comfortably longer than Dolphin's flush interval without adding noticeable lag
# after a game ends.
DEBOUNCE_SECONDS = 2.0
# How often the debounce worker re-checks pending files' sizes.
POLL_INTERVAL = 1.0


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def is_slp(path):
    return path.lower().endswith(".slp")


class PendingFiles:
    """
    Thread-safe registry of files waiting to settle.

    For each path we track its last observed size and the wall-clock time that
    size was first seen. The event thread only ever *touches* (adds/refreshes)
    entries; the worker thread reads sizes and decides when one is stable.
    """

    def __init__(self):
        self._lock = threading.Lock()
        # path -> {"size": int, "since": float}
        self._files = {}

    def touch(self, path):
        """Mark a path as active/changed; resets its stability clock."""
        with self._lock:
            self._files[path] = {"size": -1, "since": time.monotonic()}

    def snapshot(self):
        with self._lock:
            return dict(self._files)

    def update_size(self, path, size):
        with self._lock:
            entry = self._files.get(path)
            if entry is None:
                return
            if size != entry["size"]:
                entry["size"] = size
                entry["since"] = time.monotonic()

    def discard(self, path):
        with self._lock:
            self._files.pop(path, None)


class SlpEventHandler(FileSystemEventHandler):
    """Feeds new/modified .slp paths into the pending registry."""

    def __init__(self, pending):
        self.pending = pending

    def _handle(self, path):
        if is_slp(path):
            self.pending.touch(os.path.abspath(path))

    def on_created(self, event):
        if not event.is_directory:
            self._handle(event.src_path)

    def on_modified(self, event):
        if not event.is_directory:
            self._handle(event.src_path)

    def on_moved(self, event):
        # Dolphin sometimes writes to a temp name and renames on completion.
        if not event.is_directory:
            self._handle(event.dest_path)


def debounce_worker(pending, stop_event):
    """
    Loop until stopped: for every pending file, check whether its size has been
    stable for DEBOUNCE_SECONDS, and if so ingest it.

    The SQLite connection is created and used solely in this thread -- sqlite3
    connections aren't safe to share across threads, and the event thread never
    touches the DB.
    """
    conn = ingest.connect(config.DB_PATH)
    try:
        while not stop_event.is_set():
            now = time.monotonic()
            for path, entry in pending.snapshot().items():
                try:
                    size = os.path.getsize(path)
                except FileNotFoundError:
                    # Renamed or deleted out from under us; forget it.
                    pending.discard(path)
                    continue
                except OSError:
                    # Locked mid-write on Windows; try again next tick.
                    continue

                if size != entry["size"]:
                    pending.update_size(path, size)
                    continue

                if size == 0:
                    continue  # placeholder file, nothing written yet

                if now - entry["since"] >= DEBOUNCE_SECONDS:
                    ingest_stable(conn, path)
                    pending.discard(path)

            stop_event.wait(POLL_INTERVAL)
    finally:
        conn.close()


def ingest_stable(conn, path):
    """
    Ingest a file whose size has settled. ingest_file() already swallows parse
    errors into the parse_failures table, but a file that Dolphin still holds a
    lock on can raise on open before that -- catch it here and let the next
    filesystem event re-queue it rather than crashing the worker.
    """
    try:
        outcome = ingest.ingest_file(conn, path, verbose=False)
        conn.commit()
    except (PermissionError, OSError) as exc:
        # Still locked; don't record a failure, just log and drop it. A later
        # modify/close event will put it back in the queue.
        log(f"deferred (locked): {os.path.basename(path)} ({exc})")
        return

    name = os.path.basename(path)
    if outcome == "added":
        row = conn.execute(
            "SELECT opp_char, result, stage FROM games WHERE file_path = ?",
            (os.path.abspath(path),),
        ).fetchone()
        if row:
            log(f"added: {name}  vs {row['opp_char']} on {row['stage']} -> {row['result']}")
        else:
            log(f"added: {name}")
    elif outcome == "skipped":
        log(f"skipped (not your 1v1): {name}")
    else:  # failed -> already recorded in parse_failures
        log(f"failed to parse: {name} (see parse_failures)")


def main():
    if not os.path.isdir(config.REPLAY_DIR):
        raise SystemExit(f"Replay folder not found: {config.REPLAY_DIR}")

    pending = PendingFiles()
    stop_event = threading.Event()

    worker = threading.Thread(
        target=debounce_worker, args=(pending, stop_event), daemon=True
    )
    worker.start()

    observer = Observer()
    observer.schedule(SlpEventHandler(pending), config.REPLAY_DIR, recursive=True)
    observer.start()

    log(f"Watching {config.REPLAY_DIR} (recursive). Ctrl-C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log("Stopping...")
    finally:
        observer.stop()
        observer.join()
        stop_event.set()
        worker.join(timeout=5)
        log("Stopped.")


if __name__ == "__main__":
    main()
