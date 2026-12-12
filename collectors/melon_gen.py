#!/usr/bin/env python3
"""멜론 세대별 차트를 수집하고 10대와 20대 순위를 합산합니다."""
from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from dataclasses import replace
from datetime import datetime
from typing import Any

import requests
from bs4 import BeautifulSoup

from collectors.melon import (
    DEFAULT_ALBUM_CACHE_TTL,
    add_melon_arguments,
    collect_melon_chart,
    configure_logging,
    fetch_melon_album_name,
    load_album_cache,
    save_album_cache,
    run_tracks_pipeline,
)
from playlists.sync import SourceTrack, load_dotenv, unique_values
from charts.scoring import calculate_combined_genz_score
from hype_db.common import KST, load_sync_config, sync_date


DEFAULT_MELON_GEN_URL = "https://kkosvc.melon.com/mwk/chart/gen.htm?gen={gen}"
LOG = logging.getLogger("melon_gen_to_ytmusic_crawl")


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


def merge_melon_generation_tracks(
    tracks_gen1: list[SourceTrack],
    tracks_gen2: list[SourceTrack],
    *,
    top_k: int = 50
) -> tuple[str, str, list[SourceTrack], list[dict]]:
    """Keep the first metadata and the best rank from each generation."""
    task = next((task for task in load_sync_config() if task.get("job_name") == "Gen-Z-Daily"), {})
    weights = {"1": 0.60, "2": 0.40}
    for source in task.get("source_urls", []):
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Melon generation chart to YouTube Music crawler.")
    parser.add_argument("--env-file", default=".env", help=argparse.SUPPRESS)
    parser.add_argument("--melon-generation-gens", nargs="+", default=["1", "2"], help="Melon generation chart ids to process, e.g. 1 2")
    parser.add_argument("--track-limit", type=int, default=100)
    parser.add_argument("--top-k", type=int, default=100)
    parser.add_argument("--yt-auth", help=argparse.SUPPRESS, default='.secrets/browser.json')
    parser.add_argument("--yt-oauth-client-id", help=argparse.SUPPRESS)
    parser.add_argument("--yt-oauth-client-secret", help=argparse.SUPPRESS)
    parser.add_argument("--yt-playlist-id", help=argparse.SUPPRESS, default='PLtawHGpcUVZXC7USbMWiv9sbdFAHpTKqL')
    parser.add_argument("--job-name")
    parser.add_argument("--playlist-name")
    parser.add_argument("--chart-date")
    add_melon_arguments(parser)
    return parser.parse_args()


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


def main() -> int:
    args = parse_args()
    load_dotenv(args.env_file)
    configure_logging()
    generations = args.melon_generation_gens
    if not generations:
        LOG.error("No Melon generation ids provided.")
        return 1

    load_album_cache(read_only=args.dry_run)
    args.job_name = args.job_name or "Gen-Z-Daily"
    args.source_variant = "combined"
    args.playlist_name = args.playlist_name or "mel_zdc_to_ytm"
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


if __name__ == "__main__":
    from operations.validation import run_locked_cli
    try:
        raise SystemExit(run_locked_cli(main))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
