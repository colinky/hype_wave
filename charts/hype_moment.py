#!/usr/bin/env python3
"""
hype_moment.py
--------------
Aggregates the daily Hype Index metrics and updates the Hypex playlist on YouTube Music.
"""
import argparse
import logging
import os
from datetime import datetime, timedelta, timezone
from hype_db.reports import load_hype_chart
from playlists.sync import make_ytmusic, update_ytmusic_playlist

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
LOG = logging.getLogger("hypex_aggregator")
# Parent orchestration must not infer calculation success from a publish audit:
# authentication and a pending-run guard can fail before that audit exists.
EXIT_CALCULATION_FAILED = 2
EXIT_HISTORY_EXPORT_FAILED = 3
EXIT_PUBLICATION_FAILED = 4


def parse_history_date(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("history date must use YYYY-MM-DD") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Hypex aggregated playlist.")
    parser.add_argument("--history-json", default="docs/api/history.json")
    parser.add_argument("--yt-playlist-id", required=True, help="Target YouTube Music Playlist ID")
    parser.add_argument("--job-name", default="Hype-Wave-Daily")
    parser.add_argument("--playlist-name", default="Hype Wave Daily")
    parser.add_argument("--limit", type=int, default=100, help="Number of songs to include")
    parser.add_argument("--yt-auth", default=".secrets/browser.json")
    parser.add_argument(
        "--history-date",
        type=parse_history_date,
        help="Require this Hype date when publishing, or inspect a historical date with --dry-run",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()


    kst_now = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=9)))

    try:
        if args.limit <= 0:
            raise ValueError("Hype playlist limit must be positive")
        history_date, report = load_hype_chart(args.history_date if args.dry_run else None, dry_run=args.dry_run)
        if args.history_date and history_date != args.history_date:
            raise ValueError(f"Requested Hype date {args.history_date} differs from latest date {history_date}")
    except Exception as exc:
        LOG.error("DB hype calculation failed: %s", exc)
        return EXIT_CALCULATION_FAILED

    top_songs = report[:args.limit]
    video_ids = [song["video_id"] for song in top_songs]
    desc = (
        "Hype Wave Daily\nBased on Apple Music, Melon, and YT Music charts.\n\n"
        f"Chart date: {history_date}\n\nTop 3 Hype Now:\n"
    )
    for i, song in enumerate(top_songs[:3], 1):
        desc += f"{i}. {song['title']} - {song['artist']} (Index: {int(song['hype_index'])})\n"
    desc += f"\nLast updated: {kst_now:%Y-%m-%d}\n- colinky.github.io/hype_wave"

    LOG.info(f"Aggregated {len(video_ids)} songs for Hypex playlist.")
    if args.dry_run:
        LOG.info("Dry run completed from DB; no playlist authentication or mutation.")
        return 0

    if os.environ.get("HYPE_DEFER_HISTORY_EXPORT") not in {"1", "true", "TRUE"}:
        try:
            from hype_db import export_frontend_history

            export_frontend_history(
                args.history_json, full_rebuild=bool(args.history_date),
                expected_date=history_date,
            )
        except Exception as exc:
            LOG.error("Hype history export failed: %s", exc)
            return EXIT_HISTORY_EXPORT_FAILED

    try:
        ytmusic = make_ytmusic(args.yt_auth)
        update_ytmusic_playlist(
            ytmusic,
            args.yt_playlist_id,
            video_ids,
            description=desc,
            dry_run=args.dry_run,
            service="hypex",
            job_name=args.job_name,
            playlist_name=args.playlist_name,
        )
    except Exception as exc:
        LOG.error("Hype playlist publication failed after calculation completed: %s", exc)
        return EXIT_PUBLICATION_FAILED

    LOG.info("Hype Moment sync completed.")
    return 0

if __name__ == "__main__":
    from operations.validation import run_locked_cli
    raise SystemExit(run_locked_cli(main))
