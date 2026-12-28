"""Process-level database writer lock and explicit cache flushing."""
from __future__ import annotations
import os
from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar
from hype_db.schema import connect


EXIT_PUBLICATION_BLOCKED = 5
EXIT_SOURCE_NOT_UPDATED = 6
EXIT_SOURCE_VALIDATION_FAILED = 7
_writer_lock_held = ContextVar('hype_writer_lock_held', default=False)


class PlaybackBlocked(RuntimeError):
    """An uncertain/unavailable selection must not become a completed snapshot."""


@contextmanager
def sync_run_lock():
    """One cooperative writer across scheduled runs, local runs and incident repair."""
    if _writer_lock_held.get():
        yield
        return
    token = _writer_lock_held.set(True)
    try:
        with _acquire_sync_run_lock():
            yield
    finally:
        _writer_lock_held.reset(token)


@contextmanager
def _acquire_sync_run_lock():
    if os.environ.get("HYPE_SYNC_PARENT_PID") == str(os.getppid()):
        yield
        return
    # Committing leaves the session lock held until the connection closes.
    with connect(read_only=True) as conn:
        conn.execute("SET application_name = 'hype-wave-sync-lock'")
        acquired = conn.execute("SELECT pg_try_advisory_lock(1847391027)").fetchone()[0]
        conn.commit()
        if not acquired:
            raise PlaybackBlocked("Another synchronization or incident repair owns the write lock")
        yield


def run_locked_cli(main):
    """Lock standalone writers while an actual sync_all child shares its parent's lock."""
    import argparse
    from playlists.sync import BILINGUAL_CACHE, LOG, PlaylistPublicationBlocked, load_dotenv

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--dry-run", action="store_true")
    args, _ = parser.parse_known_args()
    load_dotenv(args.env_file)
    if args.env_file == ".env":
        load_dotenv(str(Path(__file__).resolve().parents[1] / ".secrets" / ".env"))
    if args.dry_run:
        return main()
    with sync_run_lock():
        try:
            result = main()
        except PlaylistPublicationBlocked as exc:
            LOG.error("%s", exc)
            result = EXIT_PUBLICATION_BLOCKED
        # A failed save must affect the exit status, while the writer lock is held.
        BILINGUAL_CACHE.flush()
        return result
