#!/usr/bin/env python3
"""Merge public Spotify playlists from embed pages and update YouTube Music."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import sys
import time
from typing import Any

import requests

from collectors.common import add_matching_arguments, match_and_publish, prepare_crawl
from playlists.sync import SourceTrack, get_resilient_session, load_dotenv

http_session = get_resilient_session()
DEFAULT_SPOTIFY_PLAYLIST_URL = "https://open.spotify.com/playlist/37i9dQZF1DWT9uTRZAYj0c"
SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{22}")
ALBUM_TITLE_FIELDS = (
    "albumName", "album_name", "albumTitle", "album_title",
    "releaseName", "release_name", "releaseTitle", "release_title",
)
TRACK_REFERENCE = re.compile(
    r"(?:spotify:track:|(?:https?://open\.spotify\.com)?/(?:intl-[^/]+/)?track/)?"
    r"([A-Za-z0-9]+)/?(?:[?#].*)?"
)

LOG = logging.getLogger("spotify_to_ytmusic_crawl")


def spotify_playlist_id(value: str) -> str:
    match = re.search(r"(?:playlist/|spotify:playlist:)([A-Za-z0-9]+)", value)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9]+", value):
        return value
    raise ValueError(f"Could not parse Spotify playlist id: {value}")


def text_field(value: Any) -> str:
    return str(value or "").strip() if not isinstance(value, (dict, list)) else ""


def first_text_from_mapping(value: Any, keys: tuple[str, ...] = ("name", "title")) -> str:
    if not isinstance(value, dict):
        return text_field(value)
    for key in keys:
        text = text_field(value.get(key))
        if text:
            return text
    return ""


def candidate_album_name(value: Any) -> str:
    if not isinstance(value, dict):
        return ""

    title = first_text_from_mapping(value, ALBUM_TITLE_FIELDS)
    if title:
        return title
    for key in ("album", "albumOfTrack", "release", "releaseOfTrack"):
        title = first_text_from_mapping(value.get(key))
        if title:
            return title
    return ""


def iter_mappings(value: Any):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from iter_mappings(nested)
    elif isinstance(value, list):
        for item in value:
            yield from iter_mappings(item)


def _mapping_track_id(row):
    # A playlist, artist or album URI cannot identify a recording.
    uri = row.get("uri")
    if isinstance(uri, str) and uri.startswith("spotify:") and not uri.startswith("spotify:track:"):
        return ""
    ids = set()
    for key in ("id", "uri", "shareUrl", "url"):
        value = row.get(key)
        if isinstance(value, str) and (match := TRACK_REFERENCE.fullmatch(value)):
            ids.add(match.group(1))
    if not ids:
        return text_field(row.get("gid"))
    return ids.pop() if len(ids) == 1 else ""


def mapping_has_track_id(value: dict[str, Any], track_id: str) -> bool:
    return bool(track_id) and _mapping_track_id(value) == track_id


def _page_albums(data):
    albums = {}
    for row in iter_mappings(data):
        song_id = _mapping_track_id(row)
        if song_id and song_id not in albums:
            album = candidate_album_name(row)
            if album:
                albums[song_id] = album
    return albums


def _item_album(item, track_id):
    if not track_id or mapping_has_track_id(item, track_id):
        return candidate_album_name(item)
    return ""


def album_name_from_page_data(item: dict[str, Any], data: dict[str, Any], track_id: str) -> str:
    return _item_album(item, track_id) or _page_albums(data).get(track_id, "")


def _public_entity(session, kind, key):
    """Use only the requested Spotify entity, never recommendations from the page."""
    url = f"https://open.spotify.com/{kind}/{key}"
    response = session.get(url, timeout=8, allow_redirects=False)
    response.raise_for_status()
    if response.status_code != 200 or response.url != url:
        return {}
    state = re.search(rb'<script\b[^>]*\bid="initialState"[^>]*>([^<]+)</script>', response.content)
    if not state:
        return {}
    entities = json.loads(base64.b64decode(state[1]))["entities"]["items"]
    uri = f"spotify:{kind}:{key}"
    entity = entities.get(uri) or {}
    return entity if entity.get("uri") == uri and entity.get("id", key) == key else {}


def _album_pair(track):
    # Individual track pages and older playlists use albumOfTrack.
    # New playlist items expose the album as the track's parent.
    album = track.get("albumOfTrack") or {}
    if not album:
        album = (track.get("identityTrait") or {}).get("contentHierarchyParent") or {}
    name = album.get("name") or (album.get("identityTrait") or {}).get("name")
    uri = album.get("uri") or ""
    if isinstance(name, str) and name.strip() and re.fullmatch(r"spotify:album:[A-Za-z0-9]{22}", uri):
        return name.strip(), uri.removeprefix("spotify:album:")
    return None


def _playlist_albums(entity):
    for item in (entity.get("content") or {}).get("items") or []:
        wrapped = item.get("itemV3") or item.get("itemV2") or {}
        track = wrapped.get("data") or {}
        song_id = _mapping_track_id(track)
        if song_id and track.get("uri") == f"spotify:track:{song_id}":
            album = _album_pair(track)
            if album:
                yield song_id, album


def _album_requests(urls, missing, albums):
    for url in urls:
        yield "playlist", spotify_playlist_id(url)
    for song_id in missing:
        if song_id not in albums:
            yield "track", song_id


def enrich_spotify_albums(urls, tracks):
    """Resolve missing albums once across all playlists and both locales."""
    missing = dict.fromkeys(t.song_id for t in tracks if not t.album and SPOTIFY_ID.fullmatch(t.song_id or ""))
    if not missing:
        return

    albums = {}
    failures = 0
    started = 0.0
    # Keep optional requests one second apart, without automatic retries on throttling.
    with requests.Session() as session:
        for kind, key in _album_requests(urls, missing, albums):
            delay = 1 - (time.monotonic() - started)
            if delay > 0:
                time.sleep(delay)
            started = time.monotonic()
            try:
                entity = _public_entity(session, kind, key)
                if kind == "playlist":
                    if entity:
                        albums.update(_playlist_albums(entity))
                        failures = 0
                        continue
                elif album := _album_pair(entity):
                    albums[key] = album
                    failures = 0
                    continue
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 429):
                    LOG.warning("Stopping Spotify album lookup after HTTP %s.", exc.response.status_code)
                    break
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
                LOG.debug("Spotify %s metadata unavailable for %s: %s", kind, key, exc)
            failures += 1
            if failures == 3:
                break

    for track in tracks:
        if not track.album and track.song_id in albums:
            track.album, track.album_id = albums[track.song_id]
    resolved = len(missing.keys() & albums.keys())
    LOG.info("Spotify albums resolved for %d/%d missing track IDs.", resolved, len(missing))
    if resolved < len(missing):
        LOG.warning("Spotify album unavailable for %d track IDs. Keeping the source tracks.", len(missing) - resolved)


def _embed_tracks(data, *, market, limit):
    props = data.get("props", {}).get("pageProps", {})
    entity = props.get("state", {}).get("data", {}).get("entity") or props.get("entity", {})
    # An explicitly empty trackList must not fall through to a different list.
    if "trackList" in entity:
        items = entity["trackList"]
    elif "tracks" in entity:
        items = entity["tracks"]
    else:
        items = entity.get("content", {}).get("items", [])

    tracks = []
    page_albums = None
    for item in items:
        title = item.get("title", "").strip()
        if not title:
            continue
        artist = item.get("subtitle", "").strip()
        song_id = (item.get("uri") or item.get("id") or "").rsplit(":", 1)[-1]
        album = _item_album(item, song_id)
        if not album and song_id:
            # Index the page only once and only when a track lacks its own album.
            if page_albums is None:
                page_albums = _page_albums(data)
            album = page_albums.get(song_id, "")
        tracks.append(SourceTrack(
            rank=len(tracks) + 1, title=title, artist=artist, service="spotify",
            album=album, song_id=song_id, source="spotify_embed_scrape",
            locale="ko" if market.upper() == "KR" else "en",
        ))
        if limit and len(tracks) >= limit:
            break
    return entity, items, tracks


def fetch_spotify_tracks_scraped(
    playlist_url: str,
    *,
    market: str = "US",
    limit: int | None = None,
    enrich_albums: bool = True,
) -> tuple[str, str, list[SourceTrack], str]:
    playlist_id = spotify_playlist_id(playlist_url)
    response = http_session.get(
        f"https://open.spotify.com/embed/playlist/{playlist_id}",
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9" if market == "US" else "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        },
        params={"utm_source": "generator", "market": market, "locale": "ko" if market == "KR" else "en"},
        timeout=30,
    )
    response.raise_for_status()
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">([^<]+)</script>', response.text)
    if not match:
        raise RuntimeError(f"Could not find __NEXT_DATA__ JSON in Spotify embed page for {playlist_id}")
    data = json.loads(match.group(1))
    try:
        entity, items, tracks = _embed_tracks(data, market=market, limit=limit)
        if (entity.get("id") and entity["id"] != playlist_id) or (
                entity.get("uri") and entity["uri"] != f"spotify:playlist:{playlist_id}"):
            raise ValueError(f"Spotify returned a different playlist for {playlist_id}")
        if not items:
            LOG.warning("No tracks found in Spotify embed page for %s. This might be a private or empty playlist.", playlist_id)
        if len(items) >= 100:
            LOG.info("Note: Scraped %d tracks. Spotify embed is typically limited to the first 100 tracks.", len(tracks))
        name = entity.get("title", f"Spotify Playlist {playlist_id}")
    except Exception as exc:
        raise RuntimeError(f"Failed to parse Spotify JSON: {exc}") from exc
    if enrich_albums:
        enrich_spotify_albums([playlist_url], tracks)
    return name, entity.get("description", ""), tracks, "spotify_embed_scrape"


def _collect_playlist(url, job_name, limit):
    from hype_db import get_expected_track_count

    name, description, tracks, _ = fetch_spotify_tracks_scraped(url, market="US", limit=limit, enrich_albums=False)
    if not tracks:
        raise ValueError("Spotify returned an empty source playlist")
    expected = get_expected_track_count(job_name)
    if expected is not None and len(tracks) != expected:
        if os.environ.get("BYPASS_TRACK_COUNT_VAL") != "true":
            raise ValueError(f"Validation Error: Scraped {len(tracks)} tracks, but expected exactly {expected} tracks.")
        LOG.warning("Track count validation bypassed. Scraped %d tracks, expected %d.", len(tracks), expected)

    try:
        _, _, localized, _ = fetch_spotify_tracks_scraped(url, market="KR", limit=limit, enrich_albums=False)
        korean = {t.song_id: t for t in localized if t.song_id}
    except Exception as exc:
        LOG.warning("Failed to fetch Korean fallback tracks for %s: %s", url, exc)
        korean = {}
    return name, description, tracks, korean


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Spotify playlist to YouTube Music crawler (Scraping version)."
    )
    parser.add_argument("--env-file", default=".env", help="dotenv file path")
    parser.add_argument("--spotify-playlist-urls", nargs="+", help="One or more Spotify playlist URLs to merge")
    parser.add_argument("--spotify-track-limit", type=int)
    parser.add_argument("--yt-auth")
    parser.add_argument("--yt-oauth-client-id")
    parser.add_argument("--yt-oauth-client-secret")
    parser.add_argument("--yt-playlist-id")
    parser.add_argument("--job-name")
    parser.add_argument("--playlist-name")
    add_matching_arguments(parser)
    parser.add_argument("--shuffle", action="store_true", help="Shuffle the tracks before saving them to the YouTube Music playlist")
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

    urls = args.spotify_playlist_urls or os.getenv("SPOTIFY_PLAYLIST_URL", DEFAULT_SPOTIFY_PLAYLIST_URL).split(",")
    urls = [url.strip() for url in urls if url.strip()]
    args = prepare_crawl(args, args.job_name or "spotify")
    limit = os.getenv("SPOTIFY_TRACK_LIMIT")
    limit = int(limit) if limit else args.spotify_track_limit

    raw_tracks, descriptions, korean = [], [], {}
    for url in urls:
        LOG.info("Processing Spotify playlist: %s", url)
        for attempt in range(1, 4):
            try:
                name, description, tracks, localized = _collect_playlist(url, args.job_name, limit)
                break
            except Exception as exc:
                LOG.error("Attempt %d failed to scrape/validate Spotify URL %s: %s", attempt, url, exc)
                if attempt == 3:
                    return 1
                time.sleep(2)

        raw_tracks.extend(tracks)
        korean.update(localized)
        descriptions.append(f"[{name}] {description or ''}".strip())
        LOG.info("Added %d raw tracks from '%s' (Raw total: %d)", len(tracks), name, len(raw_tracks))

    if not raw_tracks:
        LOG.error("No tracks collected from any of the provided URLs.")
        return 1

    # Only start optional album requests once every required source has passed.
    localized = [korean[t.song_id] for t in raw_tracks if t.song_id in korean]
    enrich_spotify_albums(urls, raw_tracks + localized)

    # Raw slots retain every source occurrence; matching uses the first source identity only.
    for rank, track in enumerate(raw_tracks, 1):
        track.rank = rank
    return match_and_publish(args, "spotify", raw_tracks, descriptions, tracks_ko_map=korean, merged=len(urls) > 1)


if __name__ == "__main__":
    from operations.validation import run_locked_cli
    try:
        raise SystemExit(run_locked_cli(main))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
