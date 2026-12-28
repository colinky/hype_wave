#!/usr/bin/env python3
"""Collect YouTube weekly ranks before resolving and publishing playable recordings."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Any

from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlparse

import requests

from playlists.sync import (
    duration_to_seconds,
    bilingual_cache_read_only,
    env_or_arg,
    get_resilient_session,
    load_dotenv,
    make_ytmusic,
    resolve_video_to_song,
    get_verified_video_metadata,
    update_ytmusic_playlist,
    write_json,
    ytmusic_url,
)
from hype_db.common import KST, dedupe_source_tracks
from collectors.common import load_verified_matching_cache, save_matches
from collectors import youtube_weekly_playlist as weekly_playlist

LOG = logging.getLogger("ytmusic_to_ytmusic_crawl")
# Browse POSTs only read chart data; playlist mutations never use this session.
http_session = get_resilient_session(backoff_factor=2, allowed_methods=frozenset({"GET", "POST"}))
DEFAULT_PLAYLIST_URL = f"https://music.youtube.com/playlist?list={weekly_playlist.PLAYLIST_ID}"
DEFAULT_YOUTUBE_CHARTS_URL = "https://charts.youtube.com/charts/TopSongs/kr/weekly"
YOUTUBE_PUBLIC_CONFIG_URL = "https://www.youtube.com/?hl=en"
ACCEPTED_MAPPING_STATUSES = {"resolved_to_song", "already_song", "cached_match", "proxy_matched", "manual_override", "kept_original_video"}
BROWSE_ENDPOINT = "https://charts.youtube.com/youtubei/v1/browse?prettyPrint=false"
BROWSE_ID = "FEmusic_analytics_charts_home"
CHART_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8"}
CHART_FIELDS = ("title", "artist", "album")


def playlist_id_from_url(value: str) -> str:
    if "list=" in value:
        return value.split("list=", 1)[1].split("&", 1)[0]
    return value


def video_id_from_url(value: str) -> str:
    parsed = urlparse(value or "")
    query_id = parse_qs(parsed.query).get("v", [""])[0]
    if query_id:
        return query_id
    match = re.search(r"(?:youtu\.be/|shorts/)([A-Za-z0-9_-]{6,})", value or "")
    return match.group(1) if match else ""


def compact_date(value: str | None) -> str:
    value = str(value or "").strip()
    return value.replace("-", "") if re.fullmatch(r"\d{8}|\d{4}-\d{2}-\d{2}", value) else ""


def _chart_day(value):
    try:
        return datetime.strptime(compact_date(value), "%Y%m%d")
    except ValueError:
        return None


def dashed_date(value: str | None) -> str:
    day = _chart_day(value)
    return day.strftime("%Y-%m-%d") if day else ""


def infer_chart_period_end_from_path(path: str | Path | None) -> str:
    match = re.search(r"\d{8}", Path(path).name) if path else None
    return dashed_date(match[0]) if match else ""


def default_week_start(chart_period_end: str | None) -> str:
    end = _chart_day(chart_period_end)
    return (end - timedelta(days=6)).strftime("%Y-%m-%d") if end else ""


def youtube_charts_period_url(base_url: str, start: str | None, end: str | None) -> str:
    parsed = urlparse(base_url)
    path = parsed.path.rstrip("/")
    # YouTube Charts does not serve historical weekly pages at
    # /YYYYMMDD-YYYYMMDD reliably. Always load the normal chart page and pass
    # the requested end date only to the internal browse API query.
    path = re.sub(r"/\d{8}-\d{8}$", "/weekly", path)
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def youtube_charts_browse_query(chart_period_end: str | None) -> str:
    query = {
        "perspective": "CHART_DETAILS",
        "chart_params_country_code": "kr",
        "chart_params_chart_type": "TRACKS",
        "chart_params_period_type": "WEEKLY",
    }
    end_date = compact_date(chart_period_end)
    if end_date:
        query["chart_params_end_date"] = end_date
    return urlencode(query)


def youtube_charts_source_info(
    page_url: str,
    chart_period_end: str | None,
    *,
    csv_url_candidates: list[str] | None = None,
) -> dict[str, Any]:
    csv_url_candidates = csv_url_candidates or []
    return {
        "page_url": page_url,
        "csv_url": csv_url_candidates[0] if csv_url_candidates else "",
        "csv_url_candidates": csv_url_candidates,
        "csv_delivery": "static_csv_url" if csv_url_candidates else "client_generated_blob",
        "browse_api_endpoint": BROWSE_ENDPOINT,
        "browse_api_path": "/youtubei/v1/browse?prettyPrint=false",
        "browse_api_browse_id": BROWSE_ID,
        "browse_api_query": youtube_charts_browse_query(chart_period_end),
        "note": (
            "YouTube Charts download button generates a CSV Blob in browser JS from browse API data; "
            "no static CSV URL is exposed when csv_url is empty."
        ),
    }


def _chart_get(url):
    response = http_session.get(url, headers=CHART_HEADERS, timeout=30)
    response.raise_for_status()
    return response


def discover_youtube_charts_source_info(
    url: str,
    *,
    chart_period_start: str | None = None,
    chart_period_end: str | None = None,
) -> dict[str, Any]:
    fetch_url = youtube_charts_period_url(url, chart_period_start, chart_period_end)
    try:
        candidates = find_csv_urls(_chart_get(fetch_url).text, fetch_url)
    except Exception as exc:
        info = youtube_charts_source_info(fetch_url, chart_period_end)
        if str(exc):
            info["discovery_error"] = str(exc)
        return info
    return youtube_charts_source_info(fetch_url, chart_period_end, csv_url_candidates=candidates)


def record_chart_source_audit(conn, *, job_name, start, end, fetched_start, fetched_end, status,
                              entry_count, source, message):
    from hype_db import reference_period_for_date

    expected_period = reference_period_for_date(job_name, end) if end else ""
    conn.execute(
        """INSERT INTO chart_source_audit(
            audit_id, service, job_name, expected_chart_period_start, expected_chart_period_end,
            expected_reference_period, fetched_chart_period_start, fetched_chart_period_end,
            status, entry_count, source, message, created_at
        ) VALUES (%s, 'ytmusic', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (uuid.uuid4().hex, job_name, start, end, expected_period, fetched_start, fetched_end,
         status, entry_count, source, message, datetime.now(timezone.utc).replace(microsecond=0).isoformat()),
    )


def fetched_period_from_entries(entries: list[dict[str, Any]]) -> tuple[str, str]:
    if not entries:
        return "", ""
    first = entries[0]
    return str(first.get("chart_period_start") or ""), str(first.get("chart_period_end") or "")


def latest_ytmusic_reference_period(conn, job_name: str) -> str:
    from hype_db.reports import _COMPLETED_SNAPSHOT_SQL

    row = conn.execute(
        f"""SELECT MAX(p.reference_period) AS reference_period FROM playlist_order p
            WHERE p.service='ytmusic' AND p.job_name=%s AND p.source_variant='default'
              AND {_COMPLETED_SNAPSHOT_SQL}""", (job_name,),
    ).fetchone()
    return row["reference_period"] or ""


def reference_period_sort_key(value: str) -> tuple[int, int]:
    match = re.match(r"^(\d{4})-W(\d{2})$", str(value or "").strip())
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


def extract_chart_entries_from_csv(path: str | Path, *, limit: int = 100) -> list[dict[str, Any]]:
    return extract_chart_entries_from_csv_text(Path(path).expanduser().read_text(encoding="utf-8-sig"), limit=limit)


def extract_chart_entries_from_csv_text(csv_text: str, *, limit: int = 100) -> list[dict[str, Any]]:
    rows = csv.DictReader(csv_text.splitlines())
    return [_csv_entry(row, index) for index, row in enumerate(islice(rows, max(1, limit)), 1)]


def _csv_entry(row, index):
    video_id = video_id_from_url(row.get("YouTube URL") or row.get("URL") or row.get("Video URL"))
    title = row.get("Track Name") or row.get("Title", "")
    artist = row.get("Artist Names") or row.get("Artist") or row.get("Artists", "")
    entry = {
        "rank": int(row.get("Rank") or index), "video_id": video_id, "title": title, "artist": artist,
        "source": "youtube_charts_weekly_csv", "views": row.get("Views", ""),
        "previous_rank": row.get("Previous Rank", ""),
    }
    if not video_id:
        if not (title or "").strip() or not (artist or "").strip():
            raise ValueError("CSV row without a YouTube URL requires a title and artist")
        # This identity is persisted across weeks, even when the rank changes.
        identity = json.dumps([title, artist], ensure_ascii=False).encode("utf-8")
        entry["song_id"] = "fallback:ytmusic:csv:" + hashlib.sha256(identity).hexdigest()
    return entry


def compare_chart_entries(reference: list[dict[str, Any]], crawled: list[dict[str, Any]]) -> dict[str, Any]:
    by_rank = {int(row.get("rank") or 0): row for row in crawled}
    missing, videos, titles, artists = [], [], [], []
    for ref in reference:
        rank = int(ref.get("rank") or 0)
        got = by_rank.get(rank)
        if not got:
            missing.append(rank)
            continue
        if str(ref.get("video_id") or "") != str(got.get("video_id") or ""):
            videos.append({
                "rank": rank, "reference_video_id": ref.get("video_id", ""), "crawled_video_id": got.get("video_id", ""),
                "reference_title": ref.get("title", ""), "crawled_title": got.get("title", ""),
            })
        for field, differences in (("title", titles), ("artist", artists)):
            if str(ref.get(field) or "").casefold() != str(got.get(field) or "").casefold():
                differences.append({"rank": rank, f"reference_{field}": ref.get(field, ""),
                                    f"crawled_{field}": got.get(field, "")})
    return {
        "reference_count": len(reference), "crawled_count": len(crawled),
        "missing_rank_count": len(missing), "rank_video_mismatch_count": len(videos),
        "title_mismatch_count": len(titles), "artist_mismatch_count": len(artists),
        "missing_ranks": missing, "rank_video_mismatches": videos,
        "title_mismatches": titles, "artist_mismatches": artists,
    }


def looks_like_youtube_charts_csv(text: str) -> bool:
    header = next(iter(text.splitlines()), "")
    return "Rank" in header and "Track Name" in header and "YouTube URL" in header


def find_csv_urls(html: str, page_url: str) -> list[str]:
    urls: list[str] = []
    patterns = [
        r'https?://[^"\']+?\.csv(?:\?[^"\']*)?',
        r'["\'](?P<url>/[^"\']*?(?:csv|download)[^"\']*)["\']',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, html, flags=re.IGNORECASE | re.ASCII):
            raw = match.groupdict().get("url") or match.group(0).strip("\"'")
            raw = raw.replace("\\u0026", "&").replace("\\/", "/")
            full = urljoin(page_url, raw)
            if full not in urls:
                urls.append(full)
    return urls


def walk_json(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def extract_ytcfg_from_html(html: str) -> dict[str, Any]:
    config = {}
    for match in re.finditer(r"ytcfg\.set\(\s*", html):
        try:
            value, _ = json.JSONDecoder().raw_decode(html[match.end():])
            if isinstance(value, dict):
                config.update(value)
        except ValueError:
            continue
    return config


def extract_public_innertube_key(html: str) -> str:
    return _public_key(extract_ytcfg_from_html(html))


def _public_key(config):
    key = config.get("INNERTUBE_API_KEY")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Official YouTube public configuration is missing its API key")
    return key.strip()


def chart_request_with_key(url: str, key: str) -> str:
    parsed = urlparse(url)
    if (parsed.scheme, parsed.netloc, parsed.path) != ("https", "charts.youtube.com", "/youtubei/v1/browse"):
        raise ValueError("Public chart configuration may only be applied to the official browse endpoint")
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    return parsed._replace(query=urlencode({**query, "key": key})).geturl()


def extract_youtube_charts_period(data: dict[str, Any]) -> tuple[str, str]:
    def weekly(item):
        return (isinstance(item, dict) and item.get("chartType") == "CHART_TYPE_TRACKS"
                and item.get("chartPeriodType") == "CHART_PERIOD_TYPE_WEEKLY")

    requested = latest = ""
    for node in walk_json(data):
        params = node.get("chartParams")
        if weekly(params):
            requested = dashed_date(params.get("endDate")) or requested
        available = node.get("availableChartsInfo")
        if isinstance(available, list):
            for item in available:
                if weekly(item):
                    latest = dashed_date(item.get("latestEndDate")) or latest
    end = requested or latest
    return default_week_start(end), end


def best_thumbnail_url(item: dict[str, Any]) -> str:
    thumbnail = item.get("thumbnail") if isinstance(item, dict) else None
    thumbnails = thumbnail.get("thumbnails") if isinstance(thumbnail, dict) else None
    if not isinstance(thumbnails, list):
        return ""
    candidates = [row for row in thumbnails if isinstance(row, dict) and row.get("url")]
    if not candidates:
        return ""
    best = max(candidates, key=lambda row: int(row.get("width") or 0) * int(row.get("height") or 0))
    return str(best.get("url") or "")


def extract_chart_entries_from_browse_json(
    data: dict[str, Any],
    *,
    limit: int = 100,
    locale: str = "",
) -> list[dict[str, Any]]:
    """Inspect a generic browse payload. The weekly collector validates its own list first."""
    items = (item for node in walk_json(data) if isinstance(node.get("trackViews"), list)
             for item in node["trackViews"])
    return _browse_rows(items, *extract_youtube_charts_period(data), locale, limit)


def _browse_rows(items, start, end, locale, limit):
    entries = []
    for item in items:
        if not isinstance(item, dict):
            continue
        video = str(item.get("encryptedVideoId") or item.get("videoId") or "")
        if not video:
            continue
        artist = ", ".join(str(a["name"]) for a in item.get("artists") or []
                           if isinstance(a, dict) and a.get("name"))
        meta = item.get("chartEntryMetadata") or {}
        rank = meta.get("currentPosition") if isinstance(meta, dict) else None
        entries.append({
            "rank": int(rank or len(entries) + 1), "video_id": video, "song_id": video,
            "atv_external_video_id": str(item.get("atvExternalVideoId") or ""),
            "title": str(item.get("name") or ""), "artist": artist, "album": "",
            "artwork_url": best_thumbnail_url(item), "source": "youtube_charts_weekly_browse_api",
            "views": str(item.get("viewCount") or ""),
            "previous_rank": meta.get("previousPosition") if isinstance(meta, dict) else "",
            "chart_period_start": start, "chart_period_end": end, "locale": locale,
        })
        if len(entries) >= limit:
            break
    return sorted(entries, key=lambda row: row["rank"])


def merge_localized_chart_entries(primary: list[dict[str, Any]], localized: list[dict[str, Any]], locale: str) -> list[dict[str, Any]]:
    def index(field):
        return {(row.get("rank"), row[field]): row for row in localized if row.get(field)}

    by_video = index("video_id")
    by_audio = index("atv_external_video_id")
    merged = []
    for row in primary:
        rank = row.get("rank")
        match = by_video.get((rank, row.get("video_id"))) or by_audio.get((rank, row.get("atv_external_video_id")))
        out = row.copy()
        for field in CHART_FIELDS:
            key = f"{field}_{locale}"
            out[key] = match.get(field, "") if match else row.get(key, "")
        if match:
            out["artwork_url"] = row.get("artwork_url") or match.get("artwork_url", "")
        merged.append(out)
    return merged


def extract_chart_entries_from_browse_api(
    html: str,
    page_url: str,
    *,
    limit: int = 100,
    chart_period_end: str | None = None,
) -> list[dict[str, Any]]:
    config = extract_ytcfg_from_html(html)
    context = config.get("INNERTUBE_CONTEXT")
    if not isinstance(context, dict):
        LOG.warning("YouTube Charts page is missing INNERTUBE_CONTEXT; browse API is unavailable")
        return []
    try:
        api_key = _public_key(config)
    except ValueError:
        # Charts currently publishes an empty key; use YouTube's own public config.
        bootstrap = http_session.get(YOUTUBE_PUBLIC_CONFIG_URL, timeout=30)
        bootstrap.raise_for_status()
        api_key = extract_public_innertube_key(bootstrap.text)
        LOG.info("Loaded official YouTube public configuration for chart API collection")
    end_date = compact_date(chart_period_end)
    query = youtube_charts_browse_query(end_date)
    page_client = context.get("client") or {}
    locale_rows: dict[str, list[dict[str, Any]]] = {}
    for locale, accept_language in (
        ("en", "en-US,en;q=0.9,ko;q=0.8"),
        ("ko", "ko-KR,ko;q=0.9,en-US;q=0.8"),
    ):
        # Match the page's actual browse payload, not its visitor/bootstrap metadata.
        localized_context = {
            "client": {"clientName": page_client.get("clientName"),
                       "clientVersion": page_client.get("clientVersion"),
                       "hl": locale, "gl": "KR", "theme": "MUSIC",
                       "experimentIds": [], "experimentsToken": ""},
            "capabilities": {}, "request": {"internalExperimentFlags": []},
        }
        try:
            response = http_session.post(
                BROWSE_ENDPOINT,
                params={"key": api_key},
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept-Language": accept_language,
                    "Content-Type": "application/json",
                    "Origin": "https://charts.youtube.com",
                    "Referer": page_url,
                },
                json={"context": localized_context, "browseId": BROWSE_ID, "query": query},
                timeout=30,
            )
            response.raise_for_status()
            rows = extract_chart_entries_from_browser_json(response.json(), locale=locale)
            # A rank and video can repeat across weeks. Only merge the requested or first valid week.
            actual_end = compact_date(rows[0]["chart_period_end"])
            if end_date and actual_end != end_date:
                LOG.warning("Skipping %s chart ending %s, expected %s", locale, actual_end, end_date)
                continue
            end_date = actual_end
            locale_rows[locale] = rows[:limit]
        except (requests.RequestException, ValueError) as exc:
            LOG.warning("YouTube Charts browse API failed (locale=%s): %s", locale,
                        str(exc).replace(api_key, "<public-config-key>"))
    # The validated primary rows already carry their own language fields.
    if locale_rows.get("en"):
        return merge_localized_chart_entries(locale_rows["en"], locale_rows.get("ko", []), "ko")
    return merge_localized_chart_entries(locale_rows.get("ko", []), [], "en")


def _weekly_csv_rows(text, fetched_end, start, end):
    # Read one extra row so a top-101 file cannot pass as a top-100 chart.
    reader = csv.DictReader(text.lstrip("\ufeff").splitlines())
    rows = list(islice(reader, 101))
    if [r.get("Rank") for r in rows] != [str(i) for i in range(1, 101)]:
        raise ValueError("Weekly CSV requires ranks 1 through 100 in order")
    fetched_start = default_week_start(fetched_end)
    entries = [_csv_entry(row, i) for i, row in enumerate(rows, 1)]
    for row in entries:
        row.update(chart_period_start=fetched_start, chart_period_end=fetched_end, collection_method="csv")
    validate_weekly_chart(entries, chart_period_start=start, chart_period_end=end)
    return entries


def dated_csv_rows(response, start, end):
    # Only an official filename identifies the period of a downloaded CSV.
    filename = r"youtube-charts-top-songs-kr-weekly-(\d{8})\.csv"
    names = (Path(urlparse(response.url).path).name, response.headers.get("Content-Disposition", ""))
    dates = {dashed_date(n) for name in names for n in re.findall(filename, name, re.I)}
    if len(dates) != 1 or (end and dashed_date(end) not in dates):
        return []
    fetched_end = dates.pop()
    try:
        return _weekly_csv_rows(response.text, fetched_end, start, end)
    except (csv.Error, ValueError) as exc:
        LOG.warning("Discarding unusable official weekly CSV: %s", exc)
        return []


def extract_chart_entries_from_youtube_charts(
    url: str,
    *,
    limit: int = 100,
    chart_period_start: str | None = None,
    chart_period_end: str | None = None,
) -> list[dict[str, Any]]:
    """Read the official weekly chart, using a browser when HTTP/API collection fails."""
    fetch_url = youtube_charts_period_url(url, chart_period_start, chart_period_end)
    period = dict(chart_period_start=chart_period_start, chart_period_end=chart_period_end)
    try:
        page = _chart_get(fetch_url)
        for response in _csv_downloads(page, fetch_url):
            if looks_like_youtube_charts_csv(response.text):
                entries = dated_csv_rows(response, chart_period_start, chart_period_end)
                if entries:
                    return entries[:limit]

        entries = extract_chart_entries_from_browse_api(page.text, fetch_url, limit=101, chart_period_end=chart_period_end)
        if entries:
            validate_weekly_chart(entries, **period)
            for row in entries:
                row["collection_method"] = "api"
            return entries[:limit]
    except Exception as exc:
        LOG.warning("Failed to fetch YouTube Charts page or browse API: %s", exc)
    return extract_chart_entries_from_browser(fetch_url, limit=limit, **period)


def _csv_downloads(page, fetch_url):
    yield page
    for url in find_csv_urls(page.text, fetch_url):
        try:
            response = _chart_get(url)
        except Exception as exc:
            LOG.debug("Failed to fetch candidate CSV %s: %s", url, exc)
            continue
        yield response


def _check_weekly_ranks(ranks, *, ordered):
    if any(type(rank) is not int for rank in ranks):
        raise ValueError("Official weekly chart requires integer ranks")
    if (ranks if ordered else sorted(ranks)) != list(range(1, 101)):
        raise ValueError("Official weekly chart must contain each rank from 1 to 100 exactly once")


def _valid_weekly_id(row):
    video = row.get("video_id")
    if video:
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video)))
    song_id = str(row.get("song_id") or "")
    if row.get("source") == "youtube_charts_weekly_csv":
        return song_id.startswith("fallback:ytmusic:csv:")
    return (row.get("source") == weekly_playlist.SOURCE and row.get("source_unavailable") is True
            and song_id.startswith("fallback:ytmusic:playlist:"))


def validate_weekly_chart(entries, *, chart_period_start=None, chart_period_end=None):
    _check_weekly_ranks([row.get("rank") for row in entries], ordered=True)
    start, end = fetched_period_from_entries(entries)
    start_date = datetime.strptime(start, "%Y-%m-%d").date()
    end_date = datetime.strptime(end, "%Y-%m-%d").date()
    if (end_date - start_date).days != 6 or end_date > datetime.now(timezone.utc).date():
        raise ValueError("Official weekly chart period must span seven days and must not be in the future")
    if ((chart_period_start and dashed_date(chart_period_start) != start)
            or (chart_period_end and dashed_date(chart_period_end) != end)):
        raise ValueError(f"Official weekly chart period {start}..{end} differs from the requested period")
    for row in entries:
        if (row.get("chart_period_start") != start or row.get("chart_period_end") != end
                or not str(row.get("title") or "").strip() or not str(row.get("artist") or "").strip()
                or not _valid_weekly_id(row)):
            raise ValueError("Official weekly chart has inconsistent periods or incomplete track metadata")


def extract_chart_entries_from_browser_json(data, *, locale="en"):
    params, charts = [], []
    for node in walk_json(data):
        if isinstance(node.get("chartParams"), dict):
            params.append(node["chartParams"])
        if (node.get("listType") == "TOP_VIEWS_CHART" and node.get("chartPeriodType") == "CHART_PERIOD_TYPE_WEEKLY"
                and "trackViews" in node):
            charts.append(node)

    if len(params) != 1 or params[0].get("countryCode") != "kr" or params[0].get("chartType") != "CHART_TYPE_TRACKS":
        raise ValueError("Browser response is not the official South Korea songs chart")
    items = charts[0]["trackViews"] if len(charts) == 1 else None
    if (params[0].get("chartPeriodType") != "CHART_PERIOD_TYPE_WEEKLY"
            or not isinstance(items, list) or len(items) != 100):
        raise ValueError("Browser response does not contain one complete weekly Top 100")
    # Only this list proves the week and its ranks. Nested recommendations carry their own metadata.
    end = dashed_date(charts[0].get("endDate"))
    try:
        _check_weekly_ranks([item.get("chartEntryMetadata", {}).get("currentPosition") for item in items], ordered=False)
        entries = _browse_rows(items, default_week_start(end), end, locale, 100)
    except (AttributeError, TypeError, OverflowError) as exc:
        raise ValueError("Malformed weekly chart entry") from exc
    validate_weekly_chart(entries)
    for row in entries:
        row.update({f"{field}_{locale}": row[field] for field in CHART_FIELDS})
    return entries


def _browser_week(page, url):
    responses = []

    def on_response(response):
        parsed = urlparse(response.url)
        if parsed.netloc == "charts.youtube.com" and parsed.path == "/youtubei/v1/browse":
            responses.append(response)

    page.on("response", on_response)
    deadline = time.monotonic() + 45
    page.goto(url, wait_until="domcontentloaded")
    challenge = page.locator('iframe[src*="/recaptcha/"][src*="/bframe"]:visible')
    challenge_since = None
    while not responses:
        visible = challenge.count()
        now = time.monotonic()
        if responses:
            break
        if now >= deadline:
            raise TimeoutError("Official YouTube chart response was not received within 45 seconds")
        if visible:
            if challenge_since is None:
                challenge_since = now
            elif now - challenge_since >= 2:
                raise ValueError("Official YouTube Charts requires interactive reCAPTCHA "
                                 "visible for at least 2 seconds; browser collection stopped")
        else:
            challenge_since = None
        page.wait_for_timeout(100)
    response = responses[0]
    if response.status != 200:
        raise ValueError(f"Browser chart request returned HTTP {response.status}")
    return extract_chart_entries_from_browser_json(response.json())


def _calendar_label(start, end):
    first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
    label = first.strftime("%b %-d, %Y" if first.year != last.year else "%b %-d")
    tail = last.strftime("%b %-d") if first.month != last.month else str(last.day)
    return f"{label}–{tail}, {last.year}"


def extract_chart_entries_from_browser(url, *, limit=100, chart_period_start=None, chart_period_end=None):
    # shortcut: browser loads the latest week only; use dated CSVs for historical imports.
    LOG.info("Trying browser fallback for the official YouTube weekly chart")
    api_key = ""
    try:
        from playwright.sync_api import sync_playwright

        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != "charts.youtube.com" or parsed.path != "/charts/TopSongs/kr/weekly":
            raise ValueError("Browser fallback only accepts the official South Korea weekly songs URL")
        with sync_playwright() as playwright:
            if (os.environ.get("HYPE_INSTALL_WEBKIT_ON_DEMAND") == "1"
                    and not Path(playwright.webkit.executable_path).is_file()):
                LOG.info("Installing Playwright WebKit for the YouTube Charts browser fallback")
                subprocess.run([sys.executable, "-m", "playwright", "install", "webkit"],
                               check=True, timeout=180)
            with closing(playwright.webkit.launch(headless=True)) as browser:
                page = browser.new_page(locale="en-US")
                page.set_default_timeout(45000)
                # The existing HTTP client avoids Playwright's response-header size limit.
                bootstrap = http_session.get(YOUTUBE_PUBLIC_CONFIG_URL, timeout=30, allow_redirects=False)
                if bootstrap.status_code != 200:
                    raise ValueError(f"Official YouTube public configuration returned HTTP {bootstrap.status_code}")
                api_key = extract_public_innertube_key(bootstrap.text)
                # Keep the browser's own payload and render its actual official response.
                page.route("https://charts.youtube.com/youtubei/v1/browse*",
                           lambda route: route.continue_(url=chart_request_with_key(route.request.url, api_key)))
                entries = _browser_week(page, url)
                validate_weekly_chart(entries, chart_period_start=chart_period_start, chart_period_end=chart_period_end)
                start, end = fetched_period_from_entries(entries)
                actual = page.locator(".weekly-chart-calendar-selector #paper-button-container").inner_text()
                if "".join(actual.split()) != "".join(_calendar_label(start, end).split()):
                    raise ValueError("Browser's displayed weekly period differs from its chart response")
        LOG.info("Browser fallback verified 100 ranks for %s..%s", start, end)
        for row in entries:
            row["collection_method"] = "browser"
        return entries[:limit]
    except Exception as exc:
        LOG.warning("YouTube Charts browser fallback failed: %s",
                    str(exc).replace(api_key, "<public-config-key>") if api_key else exc)
        return []


def fetch_ytmusic_playlist_entries(ytmusic, playlist_url_or_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
    playlist_id = playlist_id_from_url(playlist_url_or_id)
    playlist = ytmusic.get_playlist(playlist_id, limit=limit)
    entries: list[dict[str, Any]] = []
    for idx, item in enumerate(playlist.get("tracks", [])[:limit], 1):
        artists = item.get("artists") or []
        artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict))
        entries.append({
            "source": "youtube_music_playlist",
            "rank": idx,
            "original_video_id": item.get("videoId", ""),
            "original_url": ytmusic_url(item.get("videoId")),
            "original_title": item.get("title", ""),
            "original_artist_or_channel": artist or item.get("author", ""),
            "duration_seconds_original": duration_to_seconds(item.get("duration")),
            "album": (item.get("album") or {}).get("name", "") if isinstance(item.get("album"), dict) else "",
        })
    return entries


def cached_chart_relations(conn, entries):
    """Reuse unchanged proven bindings in bulk; changed policy or identity uses full preflight."""
    from hype_db.store import get_bulk_cached_matches, _metadata_rows_equivalent, _relation_metadata_matches
    rows = {row['song_id']: row for row in entries
            if row.get('source') == 'youtube_charts_weekly_browse_api' and row.get('atv_external_video_id')}
    if not rows:
        return {}
    placeholders = ','.join('%s' for _ in rows)
    candidates = conn.execute(f'''
        SELECT sr.source_song_id, sr.related_song_id, t.track_uid,
               tl.title_ko, tl.title_en, tl.artist_ko, tl.artist_en, tl.album_ko, tl.album_en
        FROM source_song_relations sr
        JOIN platform_song_ids ps ON ps.service='ytmusic' AND ps.song_id=sr.source_song_id
        JOIN platform_song_ids pt ON pt.service='ytmusic' AND pt.song_id=sr.related_song_id AND pt.track_uid=ps.track_uid
        JOIN tracks t ON t.track_uid=ps.track_uid AND t.canonical_yt_video_id=sr.related_song_id
        JOIN yt_video_ids vs ON vs.video_id=sr.source_song_id AND vs.track_uid=t.track_uid
        JOIN yt_video_ids vt ON vt.video_id=sr.related_song_id AND vt.track_uid=t.track_uid AND vt.is_canonical=1
        JOIN track_list tl ON tl.service='ytmusic' AND tl.song_id=sr.source_song_id
        WHERE sr.service='ytmusic' AND sr.related_service='ytmusic'
          AND sr.relation_type='youtube_charts_atv_external_video_id'
          AND sr.evidence_source='youtube_charts_weekly_browse_api'
          AND vs.is_canonical=CASE WHEN sr.source_song_id=sr.related_song_id THEN 1 ELSE 0 END
          AND sr.source_song_id IN ({placeholders})
    ''', tuple(rows)).fetchall()
    policies = conn.execute('SELECT service,song_id,target_track_uid FROM manual_overrides').fetchall()
    blocked_ids = {r['song_id'] for r in policies if r['service'] == 'ytmusic'}
    blocked_uids = {r['target_track_uid'] for r in policies if r['target_track_uid']}
    cached = get_bulk_cached_matches(conn, service='ytmusic', tracks=list(rows.values()), read_only=True)
    result = {}
    for candidate in candidates:
        sid, target = candidate['source_song_id'], candidate['related_song_id']
        row, match = rows[sid], cached.get(sid) or {}
        if (sid in blocked_ids or target in blocked_ids or candidate['track_uid'] in blocked_uids
                or target != row['atv_external_video_id'] or match.get('video_id') != target
                or match.get('status') != 'cached_match'
                or match.get('track_uid') != candidate['track_uid']
                or not match.get('yt_title') or not match.get('yt_artist')
                or not _metadata_rows_equivalent(row, dict(candidate))
                or not _relation_metadata_matches(None, None, None, row,
                    {'title':match.get('yt_title'), 'artist':match.get('yt_artist'), 'album':match.get('yt_album')})):
            continue
        result[sid] = match
    return result


def preflight_chart_relations(conn, entries, ytmusic, reference_period, *, dry_run=False, metadata_cache=None):
    """Validate chart-provided official audio before consulting old video caches.

    The relation selects the chart's song asset; it does not make the source MV
    interchangeable with that audio during playlist verification.
    """
    from hype_db.store import (
        record_source_song_relation, consolidate_source_song_relation, _manual_overrides,
    )
    resolved = cached_chart_relations(conn, entries)
    metadata_cache = metadata_cache if metadata_cache is not None else {}
    LOG.info('Official audio relations: reused=%d require_preflight=%d', len(resolved),
             sum(bool(row.get('atv_external_video_id')) for row in entries) - len(resolved))
    if resolved and not dry_run:
        placeholders = ','.join('%s' for _ in resolved)
        conn.execute(f'''UPDATE source_song_relations SET last_seen_reference_period=%s, updated_at=%s
                        WHERE service='ytmusic' AND relation_type='youtube_charts_atv_external_video_id'
                          AND source_song_id IN ({placeholders}) AND last_seen_reference_period < %s''',
                     (reference_period, datetime.now(timezone.utc).isoformat(), *resolved, reference_period))
    conn.commit()
    for row in entries:
        source_id = row.get("original_video_id") or row.get("song_id") or ""
        if source_id in resolved:
            continue
        target_id = row.get("atv_external_video_id") or ""
        if row.get("source") != "youtube_charts_weekly_browse_api" or not target_id:
            continue
        if not all(re.fullmatch(r"[A-Za-z0-9_-]{11}", value) for value in (source_id, target_id)):
            LOG.warning("Ignoring invalid Charts ATV relation for %s", source_id)
            continue
        if not dry_run:
            status = record_source_song_relation(
                conn, service="ytmusic", source_song_id=source_id,
                relation_type="youtube_charts_atv_external_video_id",
                related_service="ytmusic", related_song_id=target_id,
                evidence_source=row["source"], reference_period=reference_period, payload=row,
            )
            if status == "conflict":
                continue
        overrides = _manual_overrides(conn, "ytmusic", (source_id, target_id))
        conn.commit()  # Do not hold a transaction during external metadata calls.
        if any(policy["action"].lower() in {"block", "manual_blocked"} for policy in overrides.values()):
            resolved[source_id] = {"status": "manual_blocked"}
            continue
        if source_id in overrides or not ytmusic:
            continue
        try:
            details = get_verified_video_metadata(ytmusic, target_id, metadata_cache=metadata_cache)
            if not details or details.get('music_video_type') != 'MUSIC_VIDEO_TYPE_ATV':
                raise ValueError("Target metadata is incomplete or does not identify official audio")
            # A Premium playback restriction is not missing song identity. We
            # fetch metadata only; playlist verification remains a separate gate.
            localized = details
            target = {
                "title": localized.get("title_en") or details["title"],
                "artist": localized.get("artist_en") or details["artist"],
                "album": localized.get("album_en") or localized.get("album_ko") or "",
                **localized,
            }
            result = consolidate_source_song_relation(
                conn, service="ytmusic", source_song_id=source_id,
                relation_type="youtube_charts_atv_external_video_id",
                related_service="ytmusic", related_song_id=target_id,
                source_row=row, related_row=target, dry_run=dry_run,
            )
            conn.commit()
            if result["status"] == "manual_blocked":
                resolved[source_id] = {"status": "manual_blocked"}
                continue
            if result["status"] not in {"linked", "already_linked", "would_link"}:
                LOG.warning("Charts ATV relation not approved: %s -> %s (%s)",
                            source_id, target_id, result["status"])
                continue
            resolved[source_id] = {
                "video_id": target_id, "yt_title": target["title"],
                "yt_artist": target["artist"], "yt_album": target["album"],
                "score": 1.0, "status": "cached_match",
                "query": "youtube_charts_atv_external_video_id",
            }
        except (ValueError, KeyError) as exc:
            LOG.warning("Charts ATV metadata rejected for %s -> %s: %s", source_id, target_id, exc)
        except Exception:
            # API/DB errors are not evidence of a different song. Abort rather
            # than silently falling back to the stale binding being repaired.
            LOG.exception("Charts ATV preflight failed for %s -> %s", source_id, target_id)
            raise
    return resolved


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="YouTube Music chart playlist to YouTube Music playlist sync")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--yt-auth")
    p.add_argument("--yt-oauth-client-id")
    p.add_argument("--yt-oauth-client-secret")
    p.add_argument("--yt-playlist-id")
    p.add_argument("--history-json", default="docs/api/history.json")
    p.add_argument("--source-playlist-url", default=DEFAULT_PLAYLIST_URL)
    p.add_argument("--youtube-charts-url", default=DEFAULT_YOUTUBE_CHARTS_URL)
    p.add_argument("--youtube-charts-csv")
    p.add_argument("--compare-csv", help="Compare crawled YouTube Charts rows with a downloaded CSV file")
    p.add_argument("--source-report-json", help="Write discovered chart source path/API metadata and comparison report")
    p.add_argument("--chart-period-start")
    p.add_argument("--chart-period-end")
    p.add_argument("--prefer-youtube-charts", action="store_true", default=True)
    p.add_argument("--use-source-playlist", action="store_true", help="Use --source-playlist-url instead of YouTube Charts webpage")
    p.add_argument("--job-name", default="Weekly-Hot-100")
    p.add_argument("--playlist-name", default="YouTube Music Weekly Hot 100")
    p.add_argument("--track-limit", type=int, default=100)
    p.add_argument("--search-limit", type=int, default=10)
    p.add_argument("--resolve-threshold", type=float, default=0.86)
    p.add_argument("--db-only", action="store_true", help="Persist DB/export only and skip YouTube Music playlist updates")
    p.add_argument("--no-resolve", action="store_true", help="Import chart rows without resolving chart videos through YTMusic search")
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args()


def _source_report(args, rows):
    report = discover_youtube_charts_source_info(
        args.youtube_charts_url, chart_period_start=args.chart_period_start, chart_period_end=args.chart_period_end,
    )
    if args.compare_csv:
        reference = extract_chart_entries_from_csv(args.compare_csv, limit=args.track_limit)
        comparison = report["comparison"] = compare_chart_entries(reference, rows)
        LOG.info("CSV comparison: reference=%d crawled=%d rank_video_mismatches=%d title_mismatches=%d artist_mismatches=%d",
                 len(reference), len(rows), comparison["rank_video_mismatch_count"],
                 comparison["title_mismatch_count"], comparison["artist_mismatch_count"])
    if args.source_report_json:
        path = Path(args.source_report_json).expanduser()
        write_json(path, report)
        LOG.info("Wrote YouTube Charts source report: %s", path)


def _csv_chart(args, inferred_end, start, end):
    if args.job_name == "Weekly-Hot-100":
        if not end or args.track_limit < 100:
            raise ValueError("Weekly CSV requires a period end and all 100 ranks")
        text = Path(args.youtube_charts_csv).expanduser().read_text(encoding="utf-8-sig")
        return _weekly_csv_rows(text, inferred_end or end, start, end)
    rows = extract_chart_entries_from_csv(args.youtube_charts_csv, limit=args.track_limit)
    if end:
        for row in rows:
            row.setdefault("chart_period_start", start)
            row.setdefault("chart_period_end", end)
    return rows


LOCALIZED_FIELDS = ("title_en", "artist_en", "album_en", "title_ko", "artist_ko", "album_ko", "artwork_url")


def _chart_track(row):
    video = row.get("video_id", "")
    return {
        "rank": row.get("rank"), "source": row.get("source", "youtube_charts_weekly"),
        "song_id": row.get("song_id") or video or "", "original_video_id": video,
        "original_title": row.get("title", ""), "title": row.get("title") or "",
        "original_artist_or_channel": row.get("artist", ""), "artist": row.get("artist") or "",
        "album": row.get("album", ""), "artist_ids": row.get("artist_ids", []),
        "duration_seconds_original": row.get("duration_seconds", 0),
        "atv_external_video_id": row.get("atv_external_video_id", ""),
        "source_unavailable": row.get("source_unavailable", False),
        **{key: row.get(key, "") for key in LOCALIZED_FIELDS},
    }


def _read_source(args, use_charts, client, credentials, started_at):
    """Return ranked tracks, chart end and the source receipt to save with the chart."""
    inferred_end = infer_chart_period_end_from_path(args.youtube_charts_csv)
    end = dashed_date(args.chart_period_end or inferred_end)
    if args.chart_period_end and not end:
        raise ValueError(f"Invalid chart period end: {args.chart_period_end}")
    if args.chart_period_start and not dashed_date(args.chart_period_start):
        raise ValueError(f"Invalid chart period start: {args.chart_period_start}")
    start = args.chart_period_start or default_week_start(end)
    evidence = {}
    unchanged = False
    error = ""
    rows = []
    if args.youtube_charts_csv:
        rows = _csv_chart(args, inferred_end, start, end)
    elif use_charts:
        rows = extract_chart_entries_from_youtube_charts(
            args.youtube_charts_url, limit=args.track_limit, chart_period_start=start, chart_period_end=end,
        )
        if not rows and credentials[0] and args.job_name == "Weekly-Hot-100":
            day = datetime.fromisoformat(started_at).astimezone(timezone.utc).date()
            if not end:
                end = (day - timedelta(days=(day.weekday() - 4) % 7 + 1)).isoformat()
                start = default_week_start(end)
            try:
                reader = client or make_ytmusic(*credentials, language="en")
                rows, evidence = weekly_playlist.collect_official_playlist(reader, args.job_name, start, end, as_of=day)
                validate_weekly_chart(rows, chart_period_start=start, chart_period_end=end)
                LOG.info("Using official playlist for week ending %s: %d/100 ranks changed from %s",
                         end, evidence["changed_ranks"], evidence["previous_reference_period"])
            except Exception as exc:
                rows = []
                unchanged = isinstance(exc, weekly_playlist.UnchangedPlaylist)
                error = f"Official playlist could not verify {end}: {exc}"
        if args.source_report_json or args.compare_csv:
            _source_report(args, rows)

    if not rows and not use_charts:
        if not client:
            return [], end, None
        tracks = fetch_ytmusic_playlist_entries(client, args.source_playlist_url, limit=args.track_limit)
        return [
            {**row, "song_id": row.get("song_id") or row.get("original_video_id") or "",
             "title": row.get("original_title") or "", "artist": row.get("original_artist_or_channel") or ""}
            for row in tracks
        ], end, None

    fetched_start, fetched_end = fetched_period_from_entries(rows)
    if rows:
        LOG.info("Fetched %d YouTube Charts entries for audit/reference", len(rows))
        end = end or fetched_end
        start = start or fetched_start or default_week_start(end)
    tracks = [_chart_track(row) for row in rows]
    if not use_charts:
        return tracks, end, None

    first = rows[0] if rows else {}
    source = str(first.get("source") or "youtube_charts_weekly")
    audit = dict(job_name=args.job_name, start=start, end=end, fetched_start=fetched_start, fetched_end=fetched_end,
                 entry_count=100 if unchanged else len(rows), source=weekly_playlist.SOURCE if unchanged else source)
    if not rows:
        audit.update(status="stale_source" if unchanged else "source_error",
                     message=error or "No YouTube Charts entries were available from latest weekly chart source.")
    elif not fetched_end:
        audit.update(status="validation_failed", source="youtube_charts_weekly",
                     message="YouTube Charts entries did not expose a verifiable weekly chart period.")
    else:
        message = json.dumps({"collection_method": first.get("collection_method", "api"),
                              "source_collected_at": started_at, **evidence}, ensure_ascii=False)
        audit.update(status="published", message="YouTube Charts weekly chart collected; " + message)
    return tracks, end, audit


def _check_source(audit, period, dry_run):
    """A failed source stops the job. A verified older chart leaves the current week in place."""
    from hype_db import connect
    from operations.validation import EXIT_SOURCE_VALIDATION_FAILED

    if audit["status"] != "published":
        LOG.warning("YouTube Charts weekly chart is not usable (%s). Preserving existing data and failing source validation.",
                    audit["message"])
        if not dry_run:
            with connect() as conn:
                record_chart_source_audit(conn, **audit)
        return EXIT_SOURCE_VALIDATION_FAILED
    if dry_run:
        return None
    with connect() as conn:
        latest = latest_ytmusic_reference_period(conn, audit["job_name"])
        if not latest or reference_period_sort_key(period) >= reference_period_sort_key(latest):
            return None
        message = f"YouTube Charts returned an older weekly period than playlist_order: fetched={period} latest={latest}"
        LOG.info("%s. Carrying forward existing YTMusic week.", message)
        audit.update(status="stale_source", message=message)
        record_chart_source_audit(conn, **audit)
        return 0


def _weekly_cache(conn, entries, client, period, dry_run, metadata_cache):
    # Resolve official audio first, then recheck manual policy after external reads.
    started = time.monotonic()
    relations = preflight_chart_relations(conn, entries, client, period, dry_run=dry_run, metadata_cache=metadata_cache)
    conn.commit()
    cache = load_verified_matching_cache(
        conn, service="ytmusic", tracks=[row for row in entries if row.get("original_video_id")],
        ytmusic=client, read_only=dry_run, metadata_cache=metadata_cache,
    )
    for song_id, relation in relations.items():
        current = cache.get(song_id, {})
        if current.get("status") not in {"manual_blocked", "manual_override"} and not current.get("manual_action"):
            cache[song_id] = relation
    conn.commit()
    LOG.info("Weekly relation/cache verification completed in %.2fs", time.monotonic() - started)
    return cache


def _resolve_entry(args, client, row, cached):
    original = row.get("original_video_id", "")
    status = cached.get("status")

    def unresolved(reason, status="failed"):
        return dict(mapping_status=status, mapping_reason=reason, mapping_score=0.0, resolved_video_id="")

    if not original:
        return unresolved(weekly_playlist.HELD if row.get("source_unavailable") else "missing_original_video_id")
    if status == "manual_blocked":
        return unresolved("manual_block", status)
    if args.no_resolve and status != "manual_override":
        return unresolved("resolve_skipped")
    if row.get("source_unavailable"):
        return weekly_playlist.unavailable_replacement(client, row, cached, args.search_limit)
    if cached.get("video_id"):
        return dict(
            resolved_video_id=cached["video_id"],
            resolved_title=cached.get("yt_title") or cached.get("title") or row.get("original_title", ""),
            resolved_artist=cached.get("yt_artist") or cached.get("artist") or row.get("original_artist_or_channel", ""),
            resolved_album=cached.get("yt_album") or cached.get("album") or row.get("album", ""),
            mapping_status=status or "cached_match", mapping_reason=cached.get("query") or "db_cache",
            mapping_score=float(cached.get("score") or 1.0),
        )
    if not client or row.get("source") == weekly_playlist.SOURCE:
        official = row.get("source") == weekly_playlist.SOURCE
        return dict(
            resolved_video_id=original, resolved_title=row.get("original_title", ""),
            resolved_artist=row.get("original_artist_or_channel", ""), resolved_album=row.get("album", ""),
            mapping_status="kept_original_video", mapping_score=1.0,
            mapping_reason="official_playlist_recording" if official else "db_cache_miss_no_ytmusic_fallback",
        )

    result = resolve_video_to_song(
        client, video_id=original, title=row.get("original_title", ""), artist=row.get("original_artist_or_channel", ""),
        duration_seconds=int(row.get("duration_seconds_original") or 0),
        threshold=args.resolve_threshold, search_limit=args.search_limit,
    )
    time.sleep(0.2)
    if not result.get("resolved_title") and result.get("resolved_video_id") == original:
        result["resolved_title"] = row.get("original_title", "")
    return result


def _resolve_entries(args, client, entries, cache):
    """Normalize each source and match once. Storage decides the final playlist order."""
    tracks, matches, counts = [], [], Counter()
    for row in entries:
        original = row.get("original_video_id", "")
        result = _resolve_entry(args, client, row, cache.get(original) or {})
        status = result["mapping_status"]
        counts[status] += 1
        reason = result.get("mapping_reason", "ytmusic_chart")
        video = result.get("resolved_video_id") or ""
        if row.get("source_unavailable") or reason == "resolve_skipped":
            LOG.info("[%03d/%03d] %s: %s", row["rank"], len(entries), reason, original)
        else:
            LOG.info("[%03d/%03d] %s %.3f %s -> %s", row["rank"], len(entries), status,
                     result.get("mapping_score", 0.0), original, video)

        title, artist = row.get("original_title"), row.get("original_artist_or_channel")
        album = row.get("album", "")
        if row.get("source") != "youtube_charts_weekly_browse_api":
            album = album or result.get("resolved_album", "")
        track = {
            "rank": row["rank"], "service": "ytmusic", "song_id": row["song_id"],
            "title": title or result.get("resolved_title") or "", "artist": artist or result.get("resolved_artist") or "",
            "album": album, "source": row.get("source", "youtube_music_playlist"),
            **{key: row.get(key, "") for key in LOCALIZED_FIELDS},
        }
        if status in ACCEPTED_MAPPING_STATUSES:
            status = "matched"
        elif video:
            video = ""
            reason = (reason + ";unaccepted_video_type").strip(";")
        match = {
            **track, "video_id": video, "status": status, "query": reason, "score": result.get("mapping_score", 1.0),
            "yt_title": result.get("resolved_title") or title or "",
            "yt_artist": result.get("resolved_artist") or artist or "",
            "yt_album": result.get("resolved_album") or row.get("album", ""),
        }
        if row.get("source_unavailable"):
            match.update(hold_reason=weekly_playlist.HELD, verified_video_id=video)
        tracks.append(track)
        matches.append(match)
    return tracks, matches, counts


def main() -> int:
    from hype_db import connect, reference_period_for_date
    from hype_db.store import prepare_charts

    args = parse_args()
    load_dotenv(args.env_file)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    started_at = os.environ.get("HYPE_MATCH_STARTED_AT") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    use_charts = args.prefer_youtube_charts and not args.use_source_playlist
    needs_client = not args.db_only or not args.no_resolve or (not args.youtube_charts_csv and not use_charts)
    credentials = (
        env_or_arg(args.yt_auth, "YTMUSIC_AUTH_FILE", required=needs_client),
        args.yt_oauth_client_id or os.getenv("YTMUSIC_OAUTH_CLIENT_ID", ""),
        args.yt_oauth_client_secret or os.getenv("YTMUSIC_OAUTH_CLIENT_SECRET", ""),
    )
    playlist_id = env_or_arg(args.yt_playlist_id, "YTMUSIC_PLAYLIST_ID", required=not args.db_only)
    client = make_ytmusic(*credentials, language="en") if needs_client else None

    raw, end, audit = _read_source(args, use_charts, client, credentials, started_at)
    period = reference_period_for_date(args.job_name, audit["fetched_end"] if audit else end)
    if audit:
        exit_code = _check_source(audit, period, args.dry_run)
        if exit_code is not None:
            return exit_code
    if not raw:
        LOG.error("No chart entries were collected")
        return 1

    entries = dedupe_source_tracks(raw, "ytmusic")
    LOG.info("Prepared %d raw slots and %d effective YouTube Music tracks.", len(raw), len(entries))
    metadata_cache = {}
    with (
        bilingual_cache_read_only() if args.dry_run else nullcontext(),
        connect(read_only=args.dry_run) as conn,
    ):
        if not args.dry_run:
            charts = prepare_charts("ytmusic", args.job_name, raw)
        cache = _weekly_cache(conn, entries, None if args.no_resolve else client, period, args.dry_run, metadata_cache)
        tracks, matches, counts = _resolve_entries(args, client, entries, cache)
        if args.dry_run:
            videos = list(dict.fromkeys(m["video_id"] for m in matches if m["video_id"]))
            held_ranks = [m["rank"] for m in matches if m["query"] == weekly_playlist.HELD]
        else:
            if audit:
                record_chart_source_audit(conn, **audit)
            videos, held_ranks = save_matches(
                args.history_json, service="ytmusic", job_name=args.job_name, chart_date=end, reference_period=period,
                started_at=started_at, conn=conn, charts=charts, tracks=tracks, matches=matches,
            )

    if args.db_only:
        summary = {
            "source": "youtube_music_chart_playlist", "total": len(raw), "effective_total": len(entries),
            "canonical_total": len(videos),
            **{key: counts[key] for key in ("resolved_to_song", "kept_original_video", "ambiguous", "failed", "already_song")},
            "override_used": 0,
        }
        LOG.info("Skipped YouTube Music playlist update because --db-only is set")
        LOG.info("Done. db_only=%s dry_run=%s audit=%s", args.db_only, args.dry_run, summary)
        return 0

    if not client:
        LOG.error("YTMusic client is required for playlist updates")
        return 1
    desc = f"YouTube Music Korea weekly chart sync\nLast updated: {datetime.now(KST):%Y-%m-%d}\n\nAuto-generated by Github Actions."
    publication = update_ytmusic_playlist(
        client, playlist_id, videos, description=desc, dry_run=args.dry_run, service="ytmusic",
        job_name=args.job_name, playlist_name=args.playlist_name or args.job_name, metadata_cache=metadata_cache,
        match_started_at=started_at,
    )
    mode = "partial" if held_ranks else publication["publication_mode"]
    LOG.log(logging.WARNING if mode == "partial" else logging.INFO,
            "Done. source_ranks=%d requested=%d published=%s publication_mode=%s held_ranks=%s excluded=%s",
            len(raw), len(videos), publication["actual_count"], mode, held_ranks,
            json.dumps(publication["excluded_items"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    from operations.validation import run_locked_cli
    try:
        raise SystemExit(run_locked_cli(main))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
