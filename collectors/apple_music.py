#!/usr/bin/env python3
"""
Update an existing YouTube Music playlist by crawling one or more Apple Music public web pages.

Usage:
    python -m collectors.apple_music --apple-playlist-urls <URL1> <URL2> ...

Features:
    - Supports merging multiple Apple Music playlists into a single YTMusic playlist.
    - Automatic deduplication by Apple AdamID.
    - Fetches both US (English) and KR (Korean) metadata for maximum YouTube matching accuracy.
    - Scrapes server-rendered Apple Music pages or uses Chart API when available.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup

from playlists.sync import SourceTrack, chunked, get_resilient_session, load_dotenv
from collectors.common import add_matching_arguments, match_and_publish, prepare_crawl

http_session = get_resilient_session()


DEFAULT_APPLE_PLAYLIST_URL = "https://music.apple.com/kr/playlist/top-100-south-korea/pl.d3d10c32fbc540b38e266367dc8cb00c"
DEFAULT_APPLE_CHART_LIMIT = 100
APPLE_API = "https://api.music.apple.com"
OFFICIAL_KR_LIMITS = {"KR-Top-100": 100, "KR-Top-Songs": 200}


LOG = logging.getLogger("apple_music_to_ytmusic_crawl")


class AppleLocalizationError(RuntimeError):
    pass


def _fetch_text(url, headers):
    response = http_session.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    return response.content.decode("utf-8", errors="replace")


def fetch_html(url: str) -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ko-KR;q=0.8,ko;q=0.7",
    }
    return _fetch_text(url, headers)


def find_apple_web_token(page_html: str, page_url: str) -> str:
    for source in re.findall(r'<script[^>]+src="([^"]+)"', page_html):
        if "/assets/index" not in source and "/musickit/" not in source:
            continue
        script = _fetch_text(urljoin(page_url, source), {"User-Agent": "Mozilla/5.0"})
        match = re.search(r"eyJ[a-zA-Z0-9_\-.]{100,}", script)
        if match:
            return match.group(0)
    raise RuntimeError("Could not find Apple Music web developer token in page assets.")


def find_chart_url(page_html: str, *, limit: int) -> str:
    match = re.search(r'(?P<url>/v1/catalog/kr/charts\?[^"]*types=songs)', page_html)
    if not match:
        return (
            f"{APPLE_API}/v1/catalog/kr/charts?"
            f"chart=most-played&genre=34&l=ko-KR&limit={limit}&types=songs"
        )

    parsed = urlparse(APPLE_API + html_lib.unescape(match.group("url")))
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.pop("offset", None)
    query["limit"] = str(limit)
    query["l"] = "ko-KR"
    return parsed._replace(query=urlencode(query)).geturl()


def format_artwork_url(url: str, size: int = 100) -> str:
    if not url:
        return ""
    return url.replace("{w}", str(size)).replace("{h}", str(size))


def _apple_api_headers(token: str, page_url: str = "") -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Origin": "https://music.apple.com",
        "User-Agent": "Mozilla/5.0",
    }
    if page_url:
        headers["Referer"] = page_url
    return headers


def _song_pages(token, storefront, locale, key, values, strict):
    by_isrc = key == "filter[isrc]"
    for batch in chunked(values, 25 if by_isrc else 300):
        query = {key: ",".join(batch), "l": locale}
        if by_isrc:
            query["limit"] = "25"
        url = f"{APPLE_API}/v1/catalog/{storefront}/songs?{urlencode(query)}"
        try:
            response = http_session.get(url, headers=_apple_api_headers(token), timeout=30)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            if by_isrc:
                LOG.warning("Apple %s exact-ISRC enrichment failed for %d ISRCs: %s", storefront, len(batch), exc)
            else:
                label = "equivalent" if key == "filter[equivalents]" else storefront
                LOG.warning("Apple %s song enrichment failed for %d IDs: %s", label, len(batch), exc)
            if strict:
                raise
            continue
        yield batch, payload


def _fetch_song_resource_map(
    token: str, *, storefront: str, song_ids: list[str], locale: str, equivalents: bool = False, strict: bool = False,
) -> dict[str, dict[str, Any]]:
    """Keep the requested IDs even when the US equivalent uses a different ID."""
    resources = {}
    key = "filter[equivalents]" if equivalents else "ids"
    for batch, payload in _song_pages(token, storefront, locale, key, song_ids, strict):
        returned = {str(item["id"]): item for item in payload.get("data", []) if item.get("id")}
        if not equivalents:
            resources.update(returned)
            continue
        mappings = payload.get("meta", {}).get("filters", {}).get("equivalents", {})
        for song_id in batch:
            for candidate in mappings.get(song_id, []):
                equivalent_id = str(candidate.get("id") or "")
                if equivalent_id in returned:
                    resources[song_id] = returned[equivalent_id]
                    break
    return resources


def _isrc(attrs):
    return str(attrs.get("isrc") or "").strip().upper()


def _fetch_song_resources_by_isrc(
    token: str, *, storefront: str, isrcs: list[str], locale: str, strict: bool = False,
) -> dict[str, dict[str, Any]]:
    resources = {}
    codes = list(dict.fromkeys(str(code).strip().upper() for code in isrcs if code))
    for batch, payload in _song_pages(token, storefront, locale, "filter[isrc]", codes, strict):
        for item in payload.get("data", []):
            code = _isrc(item.get("attributes") or {})
            if code in batch:
                resources.setdefault(code, item)
    return resources


def _title(attrs):
    return str(attrs.get("name") or "").strip()


def _bilingual_attributes(items, token):
    # Look up each Korean ID once. The original items still determine ranks and repeats.
    korean = {str(item["id"]): dict(item.get("attributes") or {}) for item in items if item.get("id")}
    ids = list(korean)
    details = _fetch_song_resource_map(token, storefront="kr", song_ids=ids, locale="ko-KR", strict=True)
    for song_id, attrs in korean.items():
        full = details.get(song_id, {}).get("attributes", {})
        attrs.update({key: value for key, value in full.items() if value not in (None, "")})

    equivalents = _fetch_song_resource_map(token, storefront="us", song_ids=ids, locale="en-US",
                                            equivalents=True, strict=True)
    english, missing = {}, {}
    for song_id, attrs in korean.items():
        code = _isrc(attrs)
        candidate = equivalents.get(song_id, {}).get("attributes", {})
        if code and _isrc(candidate) == code and _title(candidate):
            english[song_id] = candidate, "us_equivalent"
        elif code:
            missing[song_id] = code

    equivalent_count = len(english)
    if missing:
        exact = _fetch_song_resources_by_isrc(token, storefront="us", isrcs=list(missing.values()),
                                               locale="en-US", strict=True)
        for song_id, code in missing.items():
            candidate = exact.get(code, {}).get("attributes", {})
            if _title(candidate):
                english[song_id] = candidate, "us_isrc"

    LOG.info("Apple localization: ko=%d/%d us_equivalent=%d exact_isrc=%d ko_fallback=%d",
             sum(bool(_title(attrs)) for attrs in korean.values()), len(ids), equivalent_count,
             len(english) - equivalent_count, len(ids) - len(english))
    return korean, english


def _apple_track(attrs, rank, song_id, source, locale):
    return SourceTrack(
        rank=rank, service="apple", song_id=song_id, source=source, locale=locale,
        title=_title(attrs), artist=str(attrs.get("artistName") or "").strip(),
        album=str(attrs.get("albumName") or "").strip(),
        artwork_url=format_artwork_url((attrs.get("artwork") or {}).get("url", "")),
    )


def _localized_tracks_from_items(
    items: list[dict[str, Any]], *, token: str, source: str, authoritative_storefront: str = "kr",
) -> tuple[list[SourceTrack], dict[str, SourceTrack]]:
    is_kr = authoritative_storefront.lower() == "kr"
    if is_kr:
        korean, english = _bilingual_attributes(items, token)

    tracks, tracks_ko = [], {}
    for rank, item in enumerate(items, 1):
        item_type = str(item.get("type") or "songs")
        if item_type != "songs":
            raise ValueError(f"Unsupported Apple playlist resource type at rank {rank}: {item_type}")
        song_id = str(item.get("id") or "")
        attrs = item.get("attributes") or {}
        if not is_kr:
            tracks.append(_apple_track(attrs, rank, song_id, source, "en"))
            continue

        attrs = korean.get(song_id, attrs)
        local = _apple_track(attrs, rank, song_id, f"{source}_kr", "ko")
        if song_id:
            tracks_ko.setdefault(song_id, local)
        tracks_ko[str(rank)] = local
        primary, suffix = english.get(song_id, (attrs, "kr_fallback"))
        locale = "en" if song_id in english else "ko"
        tracks.append(_apple_track(primary, rank, song_id, f"{source}_{suffix}", locale))
    return tracks, tracks_ko


def _chart_page(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    song_charts = payload.get("results", {}).get("songs", [])
    chart = song_charts[0] if song_charts else payload
    if not isinstance(chart, dict):
        return [], ""
    return chart.get("data", []), str(chart.get("next") or payload.get("next") or "")


def _catalog_items(url, headers, *, chart_limit=None):
    """Charts stop at the requested size. Playlists read every page before validation."""
    items, seen = [], set()
    while url and (chart_limit is None or len(items) < chart_limit):
        if url in seen:
            kind = "playlist" if chart_limit is None else "chart"
            raise RuntimeError(f"Apple {kind} pagination loop detected: {url}")
        seen.add(url)
        response = http_session.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        payload = response.json()
        if chart_limit is None:
            items.extend(payload.get("data", []))
            next_path = payload.get("next")
        else:
            page, next_path = _chart_page(payload)
            items.extend(page[:chart_limit - len(items)])
        url = urljoin(APPLE_API, next_path) if next_path else ""
    return items


def _page_description(page_html):
    match = re.search(r'<meta (?:property="og:description"|name="description") content="([^"]+)"', page_html)
    return html_lib.unescape(match.group(1)) if match else ""


def fetch_apple_chart_tracks(
    page_url: str, *, limit: int,
) -> tuple[str, str, list[SourceTrack], str, dict[str, SourceTrack]]:
    page_html = fetch_html(page_url)
    token = find_apple_web_token(page_html, page_url)
    url = find_chart_url(page_html, limit=limit)
    LOG.info("Chart API URL: %s", url)
    items = _catalog_items(url, _apple_api_headers(token, page_url), chart_limit=limit)
    if not items:
        raise RuntimeError("No tracks were extracted from Apple Music charts API.")
    source = "apple_web_chart_api"
    tracks, korean = _localized_tracks_from_items(items, token=token, source=source)
    return f"Apple Music Top {len(tracks)} Songs: Korea", _page_description(page_html), tracks, source, korean


def extract_balanced_json_object(text: str, start: int) -> str:
    depth = 0
    in_string = False
    escape = False

    for idx in range(start, len(text)):
        char = text[idx]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]

    raise ValueError("Could not find the end of the embedded JSON object.")


_LOCKUP_MARKER = '"itemKind":"trackLockup"'


def extract_track_lockup_object(page_html: str) -> dict[str, Any]:
    marker_index = page_html.find(_LOCKUP_MARKER)
    if marker_index == -1:
        raise ValueError("Apple Music trackLockup JSON marker was not found.")

    object_start = page_html.rfind('{"id":"track-list', 0, marker_index)
    if object_start == -1:
        object_start = page_html.rfind("{", 0, marker_index)

    raw_json = extract_balanced_json_object(page_html, object_start)
    return json.loads(raw_json)


def parse_tracks_from_track_lockup(page_html: str) -> list[SourceTrack]:
    tracks = []
    while True:
        try:
            lockup = extract_track_lockup_object(page_html)
            if not lockup:
                break
            page_html = page_html.partition(_LOCKUP_MARKER)[2]
            title = lockup.get("title", "").strip()
            artist = lockup.get("artists", [{}])[0].get("name", "").strip()
            if title:
                tracks.append(SourceTrack(len(tracks) + 1, title, artist, service="apple", source="track_lockup"))
        except Exception as exc:
            if not tracks:
                LOG.warning("trackLockup extraction failed: %s", exc)
            break
    return tracks


def parse_tracks_from_json_ld(page_html: str) -> list[SourceTrack]:
    script = BeautifulSoup(page_html, "html.parser").find("script", type="application/ld+json")
    if not script:
        return []
    try:
        data = json.loads(script.string or "")
        if data.get("@type") != "MusicPlaylist":
            return []
        tracks = []
        for rank, item in enumerate(data.get("track", []), 1):
            if item.get("@type") != "MusicRecording":
                continue
            title = item.get("name", "").strip()
            if title:
                tracks.append(SourceTrack(rank, title, "", service="apple", source="json_ld"))
        return tracks
    except (AttributeError, TypeError, ValueError, RecursionError):
        return []


def fetch_apple_tracks(
    playlist_url: str,
    *,
    chart_limit: int,
) -> tuple[str, str, list[SourceTrack], str, dict[str, SourceTrack]]:
    if "/new/top-charts/songs" in playlist_url:
        return fetch_apple_chart_tracks(playlist_url, limit=chart_limit)

    page_html = fetch_html(playlist_url)
    title_match = re.search(r'<meta property="og:title" content="([^"]+)"', page_html)
    playlist_name = html_lib.unescape(title_match.group(1)) if title_match else "Apple Music Top 100"

    playlist_desc = _page_description(page_html)
    playlist_match = re.search(r"music\.apple\.com/([^/]+)/playlist/(?:[^/]+/)?(pl\.[a-zA-Z0-9\-]+)", playlist_url)
    if playlist_match:
        storefront, playlist_id = playlist_match.groups()
        is_kr = storefront.lower() == "kr"
        try:
            token = find_apple_web_token(page_html, playlist_url)
            url = f"{APPLE_API}/v1/catalog/{storefront}/playlists/{playlist_id}"
            headers = {"Authorization": f"Bearer {token}", "Origin": "https://music.apple.com", "Referer": playlist_url}
            response = http_session.get(url, headers=headers, timeout=30)
            data = response.json().get("data", []) if response.status_code == 200 else []
            if data:
                attrs = data[0].get("attributes") or {}
                playlist_name = attrs.get("name") or playlist_name
                description = attrs.get("description")
                if isinstance(description, dict):
                    playlist_desc = description.get("standard") or playlist_desc

            locale = "ko-KR" if is_kr else "en-US"
            items = _catalog_items(f"{url}/tracks?limit=100&l={locale}", headers)
            source = "apple_web_playlist_api"
            try:
                tracks, korean = _localized_tracks_from_items(items, token=token, source=source,
                                                               authoritative_storefront=storefront)
            except Exception as exc:
                if is_kr:
                    raise AppleLocalizationError("Apple bilingual metadata enrichment failed") from exc
                raise
            if tracks:
                LOG.info("Successfully fetched %d tracks via Apple Music playlist API (source: %s)", len(tracks), source)
                return playlist_name, playlist_desc, tracks, source, korean
        except AppleLocalizationError:
            raise
        except Exception as exc:
            LOG.warning("Failed to fetch tracks via playlist API, falling back to page parsing: %s", exc)

    tracks = parse_tracks_from_track_lockup(page_html)
    source = "track_lockup"

    if not tracks:
        LOG.warning("trackLockup returned 0 tracks, falling back to JSON-LD")
        tracks = parse_tracks_from_json_ld(page_html)
        source = "json_ld"

    if not tracks:
        raise RuntimeError("No tracks were extracted from the Apple Music web page.")

    locale = "ko" if urlparse(playlist_url).path.startswith("/kr/") else "en"
    tracks_ko_map: dict[str, SourceTrack] = {}
    for track in tracks:
        track.locale = locale
        if locale == "ko":
            tracks_ko_map[str(track.rank)] = track
    return playlist_name, playlist_desc, tracks, source, tracks_ko_map


def parse_reference_period(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise argparse.ArgumentTypeError("reference period must use YYYY-MM-DD")
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid reference period: {value}") from exc


def validate_official_options(
    job_name: str,
    playlist_urls: list[str],
    *,
    shuffle: bool,
    chart_limit: int | None = None,
) -> None:
    if job_name not in OFFICIAL_KR_LIMITS:
        return
    if len(playlist_urls) != 1:
        raise ValueError(f"{job_name} requires exactly one Apple Music source URL")
    parsed = urlparse(playlist_urls[0])
    if parsed.scheme != "https" or parsed.hostname != "music.apple.com" or not parsed.path.startswith("/kr/"):
        raise ValueError(f"{job_name} requires a music.apple.com/kr/... source URL")
    if shuffle:
        raise ValueError(f"{job_name} must preserve the authoritative Apple rank order")
    expected_limit = OFFICIAL_KR_LIMITS[job_name]
    if chart_limit is not None and chart_limit != expected_limit:
        raise ValueError(f"{job_name} requires --apple-chart-limit {expected_limit}")


def validate_raw_tracks(
    tracks: list[SourceTrack],
    *,
    chart_limit: int,
    dynamic_chart: bool,
    require_song_ids: bool,
) -> None:
    minimum = 0.95 * chart_limit if dynamic_chart else chart_limit
    if not minimum <= len(tracks) <= chart_limit:
        if os.environ.get("BYPASS_TRACK_COUNT_VAL") != "true":
            expectation = "95%-100% of" if dynamic_chart else "exactly"
            raise ValueError(f"Validation Error: Scraped {len(tracks)} tracks, but expected {expectation} {chart_limit} tracks.")
        LOG.warning("Track count validation bypassed. Scraped %d tracks, expected %d.", len(tracks), chart_limit)

    ranks = [track.rank for track in tracks]
    if ranks != list(range(1, len(tracks) + 1)):
        raise ValueError("Validation Error: Apple source ranks are not contiguous and ordered")
    if any(not track.title.strip() for track in tracks):
        raise ValueError("Validation Error: Apple source contains a track without a title")
    if require_song_ids and any(not track.song_id for track in tracks):
        raise ValueError("Validation Error: authoritative Apple source contains a track without an AdamID")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Daily Apple Music Korea Top 100 web crawler to YouTube Music updater."
    )
    parser.add_argument("--env-file", default=".env", help="dotenv file path")
    parser.add_argument("--apple-playlist-urls", nargs="+", help="One or more Apple Music playlist URLs to merge")
    parser.add_argument("--apple-chart-limit", type=int, default=DEFAULT_APPLE_CHART_LIMIT)
    parser.add_argument("--yt-auth")
    parser.add_argument("--yt-oauth-client-id")
    parser.add_argument("--yt-oauth-client-secret")
    parser.add_argument("--yt-playlist-id")
    parser.add_argument("--job-name")
    parser.add_argument("--playlist-name")
    add_matching_arguments(parser)
    parser.add_argument("--shuffle", action="store_true", help="Shuffle the tracks before saving them to the YouTube Music playlist")
    parser.add_argument("--reference-period", type=parse_reference_period)
    parser.add_argument(
        "--skip-playlist-update",
        action="store_true",
        help="Persist crawling and matching results without mutating the target playlist",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_dotenv(args.env_file)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    playlist_urls = args.apple_playlist_urls or os.environ.get(
        "APPLE_PLAYLIST_URL", DEFAULT_APPLE_PLAYLIST_URL
    ).split(",")
    playlist_urls = [url.strip() for url in playlist_urls if url.strip()]
    job_name = args.job_name or "apple_music"
    chart_limit = int(os.environ.get("APPLE_CHART_LIMIT", args.apple_chart_limit))
    try:
        validate_official_options(
            job_name,
            playlist_urls,
            shuffle=args.shuffle,
            chart_limit=chart_limit,
        )
    except ValueError as exc:
        LOG.error("%s", exc)
        return 2

    if chart_limit <= 0:
        LOG.error("APPLE_CHART_LIMIT must be positive")
        return 2

    args = prepare_crawl(args, job_name)
    raw_tracks: list[SourceTrack] = []
    tracks_ko_map: dict[str, SourceTrack] = {}
    combined_desc_parts: list[str] = []

    max_retries = 3
    for url in playlist_urls:
        LOG.info("Processing Apple Music playlist: %s", url)
        for attempt in range(1, max_retries + 1):
            try:
                p_name, p_desc, tracks, source, source_ko_map = fetch_apple_tracks(url, chart_limit=chart_limit)
                validate_raw_tracks(
                    tracks,
                    chart_limit=chart_limit,
                    dynamic_chart=source == "apple_web_chart_api",
                    require_song_ids=job_name in OFFICIAL_KR_LIMITS,
                )
                break
            except Exception as exc:
                LOG.error("Attempt %d failed to scrape/validate Apple Music URL %s: %s", attempt, url, exc)
                if attempt == max_retries:
                    return 1
                time.sleep(2)

        combined_desc_parts.append(f"[{p_name}] {p_desc or ''}".strip())
        # Validate the source ranks first. Only the merged playlist has a new order.
        for track in tracks:
            local = source_ko_map.get(str(track.rank)) or source_ko_map.get(track.song_id)
            track.rank = len(raw_tracks) + 1
            raw_tracks.append(track)
            if local:
                local.rank = track.rank
                tracks_ko_map.setdefault(track.song_id or f"rank:{track.rank}", local)
        LOG.info("Added %d raw slots from '%s' (Total raw slots: %d)", len(tracks), p_name, len(raw_tracks))

    if not raw_tracks:
        LOG.error("No tracks collected from any of the provided URLs.")
        return 1

    return match_and_publish(args, "apple", raw_tracks, combined_desc_parts,
                             tracks_ko_map=tracks_ko_map, reference_period=args.reference_period,
                             merged=len(playlist_urls) > 1)


if __name__ == "__main__":
    from operations.validation import run_locked_cli
    try:
        raise SystemExit(run_locked_cli(main))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
