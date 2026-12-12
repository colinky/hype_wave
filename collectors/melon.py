#!/usr/bin/env python3
"""멜론 일간·주간 차트 수집과 세대별 차트가 공유하는 앨범 캐시 및 게시 처리."""
from __future__ import annotations

import argparse
import glob
import logging
import os
import re
import sys
import time
from datetime import datetime
from typing import Any

from bs4 import BeautifulSoup

from collectors.common import add_matching_arguments, match_and_publish, prepare_crawl
from hype_db.common import KST
from playlists.sync import SourceTrack, get_resilient_session, load_dotenv

LOG = logging.getLogger("melon_to_ytmusic_crawl")
http_session = get_resilient_session()
MELON_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}
DEFAULT_ALBUM_CACHE_TTL = 31
_ALBUM_NAME_CACHE: dict[str, dict[str, Any]] = {}


def load_album_cache(*, read_only: bool = False) -> None:
    try:
        from hype_db import connect

        with connect(read_only=read_only) as conn:
            rows = conn.execute(
                "SELECT album_id, album_name, created_at, last_checked FROM album_metadata WHERE service = 'melon'"
            )
            for album_id, name, created, checked in rows:
                if name:
                    _ALBUM_NAME_CACHE[album_id] = {
                        "name": name, "created_at": (created or "")[:10], "last_checked": (checked or "")[:10],
                    }
        LOG.info("Loaded %d album names from DB cache.", len(_ALBUM_NAME_CACHE))
    except Exception as exc:
        LOG.warning("Failed to load album cache from DB: %s", exc)


def save_album_cache():
    if not _ALBUM_NAME_CACHE:
        return
    try:
        from hype_db import connect, utc_now_iso

        now = utc_now_iso()
        rows = (
            (album_id, item.get("name", ""), item.get("created_at") or now, item.get("last_checked") or now)
            for album_id, item in _ALBUM_NAME_CACHE.items()
        )
        with connect() as conn:
            conn.executemany("""
                INSERT INTO album_metadata(service, album_id, album_name, created_at, last_checked)
                VALUES ('melon', %s, %s, %s, %s)
                ON CONFLICT(service, album_id) DO UPDATE SET
                    album_name = excluded.album_name,
                    created_at = excluded.created_at,
                    last_checked = excluded.last_checked
                WHERE (album_metadata.album_name, album_metadata.created_at, album_metadata.last_checked)
                    IS DISTINCT FROM (excluded.album_name, excluded.created_at, excluded.last_checked)
            """, rows)
        LOG.info("Saved album cache to DB.")
    except Exception as exc:
        LOG.warning("Failed to save album cache to DB: %s", exc)


def _cache_album(album_id, name, today):
    _ALBUM_NAME_CACHE[album_id] = {"name": name, "created_at": today, "last_checked": today}


def melon_album_url(album_id: str) -> str:
    return f"https://www.melon.com/album/detail.htm?albumId={album_id}" if album_id else ""


def fetch_melon_album_name(album_id: str, ttl_days: int = DEFAULT_ALBUM_CACHE_TTL) -> str:
    if not album_id:
        return ""
    current_date = datetime.now(KST).date()
    today = current_date.isoformat()
    cached = _ALBUM_NAME_CACHE.get(album_id)
    if cached:
        cached["last_checked"] = today
        try:
            created = datetime.strptime(cached.get("created_at", today), "%Y-%m-%d").date()
            if (current_date - created).days < ttl_days:
                return cached["name"]
        except ValueError:
            pass

    try:
        LOG.info("Fetching album name for ID: %s", album_id)
        response = http_session.get(melon_album_url(album_id), headers=MELON_HEADERS, timeout=10)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        title = soup.select_one(".section_info .info .song_name") or soup.select_one(".song_name")
        if title:
            for hidden in title.select(".none, .hide, .hidden"):
                hidden.decompose()
            name = title.get_text(strip=True)
            if name:
                _cache_album(album_id, name, today)
            time.sleep(0.1)
    except Exception as exc:
        LOG.warning("Failed to fetch album name for %s: %s", album_id, exc)
    # A successful HTTP response can still contain an empty album page.
    return _ALBUM_NAME_CACHE.get(album_id, {}).get("name", "")


def _chart_date(soup):
    label = soup.select_one(".yyyymmdd")
    if not label:
        return ""
    year = label.select_one(".year")
    if not year:
        return label.get_text(strip=True)
    hour = label.select_one(".hour")
    date = year.get_text(strip=True)
    if hour and (text := hour.get_text(strip=True)):
        return f"{date} {text}"
    return date


def _link_id(row, selector):
    link = row.select_one(selector)
    match = re.search(r"\d+", link["href"]) if link else None
    return match[0] if match else ""


def fetch_melon_tracks(url: str, *, limit: int = 100) -> tuple[str, str, str, list[SourceTrack]]:
    path = next(glob.iglob(url), url)
    if os.path.exists(path) or path.endswith(".html"):
        with open(path, encoding="utf-8", errors="ignore") as f:
            html = f.read()
    else:
        response = http_session.get(url, headers=MELON_HEADERS, timeout=30)
        response.raise_for_status()
        html = response.text

    soup = BeautifulSoup(html, "html.parser")
    chart_date = _chart_date(soup)
    for hidden in soup.select(".rank02 span.checkEllipsis"):
        hidden.decompose()

    tracks = []
    rows = soup.select("#tb_list tbody tr")
    for rank, row in enumerate(rows[:max(0, limit)], 1):
        title = row.select_one(".rank01")
        artist = row.select_one(".rank02")
        album = row.select_one(".rank03")
        if not title or not artist or not album:
            continue
        song_id = row.get("data-song-no") or _link_id(row, "a[href*='goSongDetail']")
        album_id = row.get("data-album-no") or row.get("data-album-id") or _link_id(
            row, "a[href*='goAlbumDetail'], a[href*='album/detail.htm']")
        image = row.select_one(".image_typeAll img")
        artwork_url = image["src"] if image else ""
        links = artist.select("a")
        artist_name = ", ".join(a.get_text(strip=True) for a in links) if links else artist.get_text(strip=True)
        album_name = album.get_text(strip=True)
        if album_id and album_name:
            _cache_album(album_id, album_name, datetime.now(KST).date().isoformat())

        tracks.append(SourceTrack(
            rank=rank, title=title.get_text(strip=True), artist=artist_name,
            service="melon", album=album_name, source="melon_web_scrape",
            artwork_url=artwork_url, song_id=song_id, album_id=album_id, locale="ko",
        ))

    name = "Melon Chart"
    if "week" in url:
        name = "Melon Weekly Chart"
    elif "day" in url:
        name = "Melon Daily Chart"
    description = f"{chart_date} 장르종합" if chart_date else "장르종합"
    return name, description, chart_date, tracks


def add_melon_arguments(parser):
    add_matching_arguments(parser)
    parser.add_argument("--album-cache-ttl", type=int, default=DEFAULT_ALBUM_CACHE_TTL, help="TTL in days for album name cache")
    parser.add_argument("--shuffle", action="store_true", help="Shuffle the tracks before saving them to the YouTube Music playlist")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db-only", action="store_true", help="Only parse and save raw tracks to DB, skip matching and playlist updates")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Melon chart to YouTube Music crawler.")
    parser.add_argument("--env-file", default=".env", help="dotenv file path")
    parser.add_argument("--melon-urls", nargs="+", help="One or more Melon URLs to process")
    parser.add_argument("--track-limit", type=int, default=100)
    parser.add_argument("--yt-auth")
    parser.add_argument("--yt-oauth-client-id")
    parser.add_argument("--yt-oauth-client-secret")
    parser.add_argument("--yt-playlist-id")
    parser.add_argument("--job-name")
    parser.add_argument("--playlist-name")
    add_melon_arguments(parser)
    return parser.parse_args()


def resolve_melon_reference_period(job_name: str, chart_dates: list[str]) -> str | None:
    date_str = chart_dates[0] if chart_dates else ""
    match = re.search(r"(\d{4})\.(\d{2})\.(\d{2})", date_str or "")
    if not match:
        return None
    if "~" not in date_str:
        return "-".join(match.groups())
    try:
        year, week, _ = datetime(*map(int, match.groups())).isocalendar()
        return f"{year}-W{week:02d}"
    except ValueError as exc:
        LOG.warning("Invalid weekly date for %s: %s (%s)", job_name, date_str, exc)
        return None


def run_tracks_pipeline(
    args: argparse.Namespace,
    all_tracks: list[SourceTrack],
    combined_desc_parts: list[str],
    *,
    empty_message: str = "No tracks collected from any of the provided URLs.",
    reference_period: str | None = None,
) -> int:
    """Share the same source-only and publication behavior across both Melon crawlers."""
    args = prepare_crawl(args, getattr(args, "job_name", None) or "melon")
    if not all_tracks:
        LOG.error(empty_message)
        return 1
    for rank, track in enumerate(all_tracks, 1):
        track.rank = rank
    if getattr(args, "db_only", False):
        if not args.dry_run:
            from hype_db import persist_crawled_tracks

            persist_crawled_tracks(service="melon", job_name=args.job_name,
                source_variant=getattr(args, "source_variant", "default"), chart_date=args.update_date,
                reference_period=reference_period, tracks=all_tracks, source_charts=getattr(args, "source_charts", None))
        return 0
    return match_and_publish(args, "melon", all_tracks, combined_desc_parts,
                             language="ko", reference_period=reference_period)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def collect_melon_chart(source, fetch, args, *, generation=False):
    """Only return a chart after both collection and count validation succeed."""
    label = f"generation chart gen={source}" if generation else f"URL {source}"
    options = {"ttl_days": args.album_cache_ttl} if generation else {}
    limit = args.track_limit
    LOG.info("Processing Melon %s", label)
    for attempt in range(1, 4):
        try:
            name, description, date, tracks = fetch(source, limit=limit, **options)
            if not tracks:
                raise ValueError("Melon returned an empty chart")
            if len(tracks) != limit:
                if not generation or os.getenv("BYPASS_TRACK_COUNT_VAL") != "true":
                    raise ValueError(f"Expected {limit} tracks, got {len(tracks)}")
                LOG.warning("Track count validation bypassed. Scraped %d tracks, expected %d.", len(tracks), limit)
            key = int(source) if generation else source
            LOG.info("Added %d tracks from '%s'", len(tracks), name)
            return key, description, date, tracks
        except Exception as exc:
            LOG.error("Attempt %d failed to scrape/validate Melon %s: %s", attempt, label, exc)
            if attempt < 3:
                time.sleep(2)
    return None


def main() -> int:
    args = parse_args()
    load_dotenv(args.env_file)
    configure_logging()
    if not args.melon_urls:
        LOG.error("No Melon URLs provided.")
        return 1

    load_album_cache(read_only=args.dry_run)
    all_tracks, descriptions, dates = [], [], []
    for url in args.melon_urls:
        chart = collect_melon_chart(url, fetch_melon_tracks, args)
        if chart is None:
            if len(args.melon_urls) == 1:
                return 1
            continue
        _, description, date, tracks = chart
        all_tracks.extend(tracks)
        descriptions.append(description)
        dates.append(date)

    if not args.dry_run:
        save_album_cache()
    period = resolve_melon_reference_period(args.job_name or "melon", dates)
    LOG.info("Resolved Melon reference period: %s", period)
    return run_tracks_pipeline(args, all_tracks, descriptions, reference_period=period)


if __name__ == "__main__":
    from operations.validation import run_locked_cli
    try:
        raise SystemExit(run_locked_cli(main))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
