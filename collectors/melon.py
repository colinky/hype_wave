#!/usr/bin/env python3
"""멜론 일간·주간 차트, 세대별 차트 및 DJ 플레이리스트 수집."""
from __future__ import annotations

import argparse
import glob
import logging
import os
import re
import sys
import time
from dataclasses import replace
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from bs4 import BeautifulSoup

from charts.scoring import calculate_combined_genz_score
from collectors.common import add_matching_arguments, match_and_publish, prepare_crawl
from hype_db.common import KST, kst_today, load_sync_config, melon_dj_jobs, reference_period_for_date, sync_date
from operations.validation import EXIT_SOURCE_NOT_UPDATED, run_locked_cli
from playlists.sync import SourceTrack, get_resilient_session, load_dotenv, unique_values

LOG = logging.getLogger("melon_to_ytmusic_crawl")
http_session = get_resilient_session()
MELON_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}
DEFAULT_ALBUM_CACHE_TTL = 31
DEFAULT_MELON_GEN_URL = "https://kkosvc.melon.com/mwk/chart/gen.htm?gen={gen}"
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


def first_text(root: BeautifulSoup | Any, selectors: list[str]) -> str:
    for selector in selectors:
        el = root.select_one(selector)
        if not el:
            continue
        text = el.get_text(" ", strip=True)
        if text:
            return text
    return ""


def attr_first(el: Any, names: list[str]) -> str:
    for name in names:
        value = el.get(name)
        if value:
            return str(value).strip()
    return ""


def _web_track(row, rank, song_id, *, dj=False):
    for hidden in row.select(".rank02 span.checkEllipsis"):
        hidden.decompose()
    title = row.select_one(".rank01 a" if dj else ".rank01")
    artist = row.select_one(".rank02")
    album = row.select_one(".rank03")
    if not title or not artist or (not dj and not album):
        return None
    links = artist.select("a")
    artist_name = ", ".join(a.get_text(strip=True) for a in links) if links else artist.get_text(strip=True)
    album_id = row.get("data-album-no") or row.get("data-album-id") or _link_id(
        row, "a[href*='goAlbumDetail'], a[href*='album/detail.htm']")
    image = row.select_one(".image_typeAll img")
    return SourceTrack(
        rank=rank, title=title.get_text(strip=True), artist=artist_name,
        service="melon", album=album.get_text(strip=True) if album else "", source="melon_web_scrape",
        artwork_url=image.get("src", "") if image else "", song_id=song_id, album_id=album_id, locale="ko",
    )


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

    tracks = []
    rows = soup.select("#tb_list tbody tr")
    for rank, row in enumerate(rows[:max(0, limit)], 1):
        song_id = row.get("data-song-no") or _link_id(row, "a[href*='goSongDetail']")
        track = _web_track(row, rank, song_id)
        if track is None:
            continue
        if track.album_id and track.album:
            _cache_album(track.album_id, track.album, kst_today())
        tracks.append(track)

    name = "Melon Chart"
    if "week" in url:
        name = "Melon Weekly Chart"
    elif "day" in url:
        name = "Melon Daily Chart"
    description = f"{chart_date} 장르종합" if chart_date else "장르종합"
    return name, description, chart_date, tracks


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


def collect_melon_chart(source, fetch, args, *, generation=False):
    """Only return a chart after both collection and count validation succeed."""
    label = f"generation chart gen={source}" if generation else f"URL {source}"
    options = {"ttl_days": args.album_cache_ttl} if generation else {}
    limit = 100 if args.track_limit is None else args.track_limit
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


def _run_chart(args):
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


def _melon_id(item, kind):
    value = attr_first(item, [f"d-{kind}id", f"data-{kind}-id", f"data-{kind}-no", f"data-{kind}id"])
    if value:
        return value
    selector = f"a[href*='{kind}Id='], a[href*='go{kind.title()}Detail']"
    if kind == "song":
        selector += ", a[href*='playSong']"
    link = item.select_one(selector)
    if not link:
        return ""
    match = re.search(fr"{kind}Id=(\d+)|(\d{{5,}})", link["href"])
    return (match[1] or match[2]) if match else ""


def parse_melon_generation_tracks(
    html: str, gen: str, *, limit: int = 100, ttl_days: int = DEFAULT_ALBUM_CACHE_TTL,
) -> tuple[str, str, str, list[SourceTrack]]:
    soup = BeautifulSoup(html, "html.parser")
    chart_date = ""
    label = soup.select_one(".btn-box__date label")
    match = re.search(r"(\d{2})\.(\d{2})", label.get_text(strip=True)) if label else None
    if match:
        today = datetime.now(KST).date()
        month, day = map(int, match.groups())
        year = today.year - ((month, day) > (today.month, today.day))
        chart_date = datetime(year, month, day).date().isoformat()

    items = soup.select(".song.d-listen.list-song__item.list-song__item_theme_rank")
    if not items:
        items = soup.select(".list-song__item_theme_rank, .list-song__item, [d-songid], [data-song-id], [data-song-no]")

    tracks: list[SourceTrack] = []
    for idx, item in enumerate(items[:limit], 1):
        song_id = _melon_id(item, "song")
        album_id = _melon_id(item, "album")
        rank_text = first_text(item, [".rank__num", ".rank", ".list-rank", ".ranking_num", ".rank_num", ".no"])
        rank_match = re.search(r"\d+", rank_text)
        rank = int(rank_match[0]) if rank_match else idx

        title = attr_first(item, ["d-songname", "data-songname", "data-song-name", "d-song-name"])
        if not title:
            title = first_text(item, [".song__text", ".song_name", ".song__title", ".title",
                                      ".list-song__title", ".ellipsis.rank01", "a[href*='song']"])
        if not title:
            LOG.warning("Skipping Melon gen=%s row=%d because title is empty. song_id=%s", gen, idx, song_id)
            continue

        artist = attr_first(item, ["d-artistnames", "data-artistnames", "data-artist-names", "d-artist-names"])
        if not artist:
            links = item.select(".song__singer a, .list-song__artist a, .artist_name a, .artist a, a[href*='artist']")
            if links:
                artist = ", ".join(unique_values([a.get_text(strip=True) for a in links]))
            else:
                artist = first_text(item, [".song__singer", ".artist_name", ".artist", ".list-song__artist",
                                           ".list-song__subtitle", ".ellipsis.rank02"])

        artwork = attr_first(item, ["d-thumbnail", "data-thumbnail", "data-img"])
        if not artwork and (image := item.select_one("img")):
            artwork = image.get("src", "")

        album = fetch_melon_album_name(album_id, ttl_days=ttl_days) if album_id else ""
        tracks.append(SourceTrack(
            rank=rank, title=title, artist=artist, service="melon",
            album=album, source="melon_generation_chart", artwork_url=artwork,
            song_id=song_id, album_id=album_id, locale="ko",
        ))

    playlist_name = f"Melon Generation Chart {gen}0s"
    return playlist_name, playlist_name, chart_date, tracks


def _gen_z_job():
    return next((task for task in load_sync_config() if task.get("job_name") == "Gen-Z-Daily"), {})


def merge_melon_generation_tracks(
    tracks_gen1: list[SourceTrack],
    tracks_gen2: list[SourceTrack],
    *,
    top_k: int = 50
) -> tuple[str, str, list[SourceTrack], list[dict]]:
    """Keep the first metadata and the best rank from each generation."""
    weights = {"1": 0.5001, "2": 0.4999}
    for source in _gen_z_job().get("source_urls", []):
        if isinstance(source, dict) and source.get("weight") not in (None, ""):
            weights[str(source.get("gen"))] = float(source["weight"])

    tracks = {}
    ranks = {}
    for group, rows in enumerate((tracks_gen1, tracks_gen2)):
        for track in rows:
            key = track.song_id or ("name", re.sub(r"\s+", "", f"{track.title}::{track.artist}".lower()))
            tracks.setdefault(key, track)
            pair = ranks.setdefault(key, [None, None])
            if pair[group] is None or track.rank < pair[group]:
                pair[group] = track.rank

    def order(key):
        first, second = ranks[key]
        score = calculate_combined_genz_score(first, second, weights["1"], weights["2"])
        return -score, first or 999, second or 999

    keys = sorted(tracks, key=order)[:top_k]
    merged = [replace(tracks[key], rank=i, service="melon", source="melon_generation_z")
              for i, key in enumerate(keys, 1)]
    name = "Melon Generation Z Chart"
    return name, name, merged, []


def fetch_melon_generation_tracks(
    gen: str, *, limit: int = 100, ttl_days: int = DEFAULT_ALBUM_CACHE_TTL,
) -> tuple[str, str, str, list[SourceTrack]]:
    url = DEFAULT_MELON_GEN_URL.format(gen=gen)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
        "Referer": "https://m.melon.com/",
    }
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    return parse_melon_generation_tracks(response.text, gen, limit=limit, ttl_days=ttl_days)


def _changed_metadata(source_charts):
    """The merged chart uses the first title. Display metadata follows the last source."""
    from hype_db import track_list_metadata_params

    previous, changed = {}, []
    for rows in source_charts.values():
        for row in rows:
            song_id = row["song_id"]
            metadata = track_list_metadata_params(service="melon", song_id=song_id, row=row)
            if song_id in previous and previous[song_id] != metadata:
                changed.append(metadata)
            previous[song_id] = metadata
    return changed


def _finalize_generation(history_json, changed):
    try:
        from hype_db import connect, export_frontend_history

        if changed:
            from hype_db.store import _UPSERT_TRACK_LIST_SQL

            with connect() as conn:
                conn.executemany(_UPSERT_TRACK_LIST_SQL, changed)
        if os.environ.get("HYPE_DEFER_HISTORY_EXPORT") not in {"1", "true", "TRUE"}:
            export_frontend_history(history_json)
    except Exception as exc:
        LOG.warning("Failed to finalize Gen-Z metadata or history: %s", exc)


def _run_generation(args):
    generations = args.melon_generation_gens
    job = _gen_z_job()
    args.job_name = args.job_name or "Gen-Z-Daily"
    args.source_variant = "combined"
    args.playlist_name = args.playlist_name or job.get("playlist_name")
    args.yt_auth = args.yt_auth or ".secrets/browser.json"
    args.yt_playlist_id = args.yt_playlist_id or job.get("target_id")
    by_gen, descriptions, dates = {}, {}, set()
    for gen in generations:
        chart = collect_melon_chart(gen, fetch_melon_generation_tracks, args, generation=True)
        if chart is None:
            return 1
        key, description, date, tracks = chart
        by_gen[key] = tracks
        descriptions[key] = description
        dates.add(date)

    combined = set(by_gen) == {1, 2}
    if combined and (len(dates) != 1 or not date):
        LOG.error("Cannot combine Gen-Z charts without a shared source date: %s", dates)
        return 1
    period = date or args.chart_date or sync_date()

    finalize = not args.dry_run and not args.no_db_cache
    if not args.dry_run:
        # Single-generation runs renumber the original tracks in run_tracks_pipeline.
        args.source_charts = {
            variant: [vars(track).copy() for track in by_gen[key]]
            for key, variant in ((1, "gen10"), (2, "gen20")) if by_gen.get(key)
        }
    changed = _changed_metadata(args.source_charts) if finalize else []

    if combined:
        _, description, all_tracks, _ = merge_melon_generation_tracks(by_gen[1], by_gen[2], top_k=args.top_k)
        parts = [description]
    else:
        all_tracks = [track for gen in generations for track in by_gen[int(gen)]]
        parts = [descriptions[int(gen)] for gen in generations]

    if not args.dry_run:
        save_album_cache()
    result = run_tracks_pipeline(
        args, all_tracks, parts, reference_period=period,
        empty_message="No tracks collected from any of the provided Melon generation charts.",
    )
    if result == 0 and finalize:
        _finalize_generation(args.history_json, changed)
    return result


def parse_melon_dj_rows(page, start, total):
    rows = page.select("#frm .service_list_song tbody tr")
    expected = min(50, total - start + 1)
    if len(rows) != expected:
        raise ValueError(f"Melon DJ position {start}: expected {expected} rows, got {len(rows)}")
    for position, row in enumerate(rows, start):
        if first_text(row, [".rank"]) != str(position):
            raise ValueError(f"Melon DJ position missing or out of order: {position}")
        checkbox = row.select_one("input[name=input_check]")
        song_id = (checkbox.get("value") if checkbox else None) or _link_id(row, "a[href*='goSongDetail']")
        track = _web_track(row, position, song_id, dj=True)
        if not song_id.isdigit() or not track or not track.title or not track.artist:
            raise ValueError(f"Missing Melon DJ song information at position {position}")
        track.title = " ".join(track.title.split())
        track.artist = " ".join(track.artist.split())
        track.album = " ".join(track.album.split())
        yield track


def fetch_melon_dj_playlist(task):
    url, = task["source_urls"]
    seq = parse_qs(urlsplit(url).query)["plylstSeq"][0]
    response = http_session.get(url, headers=MELON_HEADERS, timeout=30)
    response.raise_for_status()
    page = BeautifulSoup(response.content, "html.parser")
    title = page.select_one('meta[property="og:title"]')
    name = " ".join(title["content"].split()) if title else task["job_name"]
    updated = first_text(page, [".section_info .meta .date"]).removesuffix("수정").strip()
    if task.get("schedule"):
        modified = datetime.strptime(updated, "%Y.%m.%d").date().isoformat()
        today = sync_date()
        period = reference_period_for_date(task["job_name"], today)
        if modified > kst_today():
            raise ValueError(f"Melon DJ modification date is in the future: {modified}")
        if modified < period:
            LOG.warning("%s: source updated %s, waiting for %s", name, modified, period)
            if today == period:
                return None
            raise ValueError(f"Melon DJ has not updated for {period}")

    count = first_text(page, [".section_contin h5.title .sum"])
    total = int(count.strip("()").replace(",", ""))
    if total <= 0:
        raise ValueError("Empty Melon DJ playlist")
    tracks = list(parse_melon_dj_rows(page, 1, total))
    for start in range(51, total + 1, 50):
        response = http_session.get(
            "https://www.melon.com/dj/playlist/djplaylist_listsong.htm",
            params={"plylstSeq": seq, "startIndex": start, "pageSize": 50},
            headers={**MELON_HEADERS, "Referer": url, "X-Requested-With": "XMLHttpRequest"}, timeout=30,
        )
        response.raise_for_status()
        tracks.extend(parse_melon_dj_rows(BeautifulSoup(response.content, "html.parser"), start, total))
    LOG.info("%s: %d Melon DJ tracks, updated %s", name, len(tracks), updated)
    return f"{name} ({updated})" if updated else name, tracks


def _run_dj(args, task):
    if args.melon_urls != task["source_urls"] or args.shuffle:
        raise ValueError("Melon DJ requires its configured URL and original order")
    if not args.db_only and args.yt_playlist_id != task["target_id"]:
        raise ValueError("YouTube Music playlist ID does not match the Melon DJ job")
    if args.track_limit is not None and args.track_limit <= 0:
        raise ValueError("Melon DJ track limit must be positive")
    result = fetch_melon_dj_playlist(task)
    if result is None:
        return EXIT_SOURCE_NOT_UPDATED
    description, tracks = result
    args.playlist_name = task["playlist_name"]
    return run_tracks_pipeline(args, tracks[:args.track_limit], [description])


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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Melon charts and DJ playlists to YouTube Music.")
    parser.add_argument("--env-file", default=".env", help="dotenv file path")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--melon-urls", nargs="+")
    source.add_argument("--melon-generation-gens", nargs="+", metavar="GEN")
    parser.add_argument("--track-limit", type=int)
    parser.add_argument("--top-k", type=int, default=100)
    parser.add_argument("--chart-date")
    parser.add_argument("--yt-auth")
    parser.add_argument("--yt-oauth-client-id")
    parser.add_argument("--yt-oauth-client-secret")
    parser.add_argument("--yt-playlist-id")
    parser.add_argument("--job-name")
    parser.add_argument("--playlist-name")
    add_matching_arguments(parser)
    parser.add_argument("--album-cache-ttl", type=int, default=DEFAULT_ALBUM_CACHE_TTL, help="TTL in days for album name cache")
    parser.add_argument("--shuffle", action="store_true", help="Shuffle the tracks before saving them to the YouTube Music playlist")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db-only", action="store_true", help="Only parse and save raw tracks to DB, skip matching and playlist updates")
    return parser.parse_args()


def main(args=None) -> int:
    args = args or parse_args()
    load_dotenv(args.env_file)
    configure_logging()
    task = melon_dj_jobs().get(args.job_name)
    if task:
        return _run_dj(args, task)
    if any("plylstSeq" in url for url in args.melon_urls or []):
        raise ValueError("Melon DJ URL requires a registered playlist job")
    load_album_cache(read_only=args.dry_run)
    return _run_generation(args) if args.melon_generation_gens else _run_chart(args)


if __name__ == "__main__":
    try:
        options = parse_args()
        raise SystemExit(run_locked_cli(lambda: main(options)))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
