"""Recover the Korean weekly Top Songs chart from YouTube Charts' own playlist."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date

from ytmusicapi.continuations import get_continuations_2025
from ytmusicapi.navigation import (
    CONTENT,
    RESPONSIVE_HEADER,
    SECTION,
    SECTION_LIST_ITEM,
    TAB_CONTENT,
    TWO_COLUMN_RENDERER,
    nav,
)
from ytmusicapi.parsers.playlists import parse_playlist_header_meta, parse_playlist_items

from playlists.sync import _read_metadata_with_retry

PLAYLIST_ID = "PL4fGSI1pDJn6jXS_Tv_N9B8Z0HTRVJE0m"
SOURCE = "youtube_charts_official_playlist"
HELD = "unavailable_no_verified_recording"


class UnchangedPlaylist(ValueError):
    """The official playlist still has the previous chart's 100 ranked songs."""


def official_playlist_rows(client):
    # The pinned ytmusicapi parser omits videoId on greyed-out items. Read the
    # source ID and the parsed metadata from the same renderer, including continuations.
    def request(body):
        return client._send_request("browse", body)

    payload = request({"browseId": "VL" + PLAYLIST_ID})
    header = nav(payload, [*TWO_COLUMN_RENDERER, *TAB_CONTENT, *SECTION_LIST_ITEM, *RESPONSIVE_HEADER])
    meta = parse_playlist_header_meta(header)
    shelf = nav(
        payload, [*TWO_COLUMN_RENDERER, "secondaryContents", *SECTION, *CONTENT, "musicPlaylistShelfRenderer"]
    )
    if (
        shelf.get("playlistId") != PLAYLIST_ID
        or meta.get("author", {}).get("id") != "FEmusic_charts"
        or meta.get("title") != "Top 100 Songs South Korea"
    ):
        raise ValueError("Unexpected official KR Top Songs playlist ID, author or title")
    if meta.get("trackCount") != 100:
        raise ValueError(f"Official KR Top Songs playlist reports {meta.get('trackCount')} songs, expected 100. "
                         "Use the dated YouTube Charts CSV to preserve missing ranks")

    def parse_rows(contents):
        rows = []
        for item in contents:
            if "continuationItemRenderer" in item:
                continue
            renderer = item["musicResponsiveListItemRenderer"]
            (track,) = parse_playlist_items([item])
            video = renderer.get("playlistItemData", {}).get("videoId")
            if track.get("videoId") and video and track["videoId"] != video:
                raise ValueError("Conflicting video IDs in a single playlist slot")
            video = video or track.get("videoId") or ""
            artists = [artist["name"] for artist in track["artists"] if artist.get("name")]
            title = track["title"]
            if not title or not artists or (video and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video)):
                raise ValueError("Incomplete official playlist slot")
            unavailable = track.get("isAvailable") is False
            if not video and not unavailable:
                raise ValueError("Available official playlist slot has no video ID")
            song_id = (
                video
                or "fallback:ytmusic:playlist:"
                + hashlib.sha256((title + "\0" + "\0".join(artists)).encode()).hexdigest()
            )
            rows.append(
                dict(
                    title=title,
                    artist=", ".join(artists),
                    album=(track.get("album") or {}).get("name", ""),
                    video_id=video,
                    song_id=song_id,
                    source_unavailable=unavailable,
                    source=SOURCE,
                    duration_seconds=track.get("duration_seconds") or 0,
                    artist_ids=[a["id"] for a in track["artists"]]
                    if all(a.get("id") for a in track["artists"])
                    else [],
                )
            )
        return rows

    rows = parse_rows(shelf["contents"])
    rows.extend(get_continuations_2025(shelf, 101 - len(rows), request, parse_rows))
    distinct = len({r["song_id"] for r in rows})
    if len(rows) != 100 or distinct != 100:
        raise ValueError(f"Official weekly playlist returned {len(rows)} rows and {distinct} distinct songs, "
                         "expected 100 of each")
    for rank, row in enumerate(rows, 1):
        row["rank"] = rank
    return rows


def _key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _same_ranked_song(row, saved):
    if row["song_id"] in (saved["song_id"], saved["official_audio_id"]):
        return True
    if row["video_id"] and not saved["song_id"].startswith("fallback:"):
        return False
    # A missing video ID gets a source-specific synthetic key in the CSV and playlist.
    credits = (row["title"].strip().casefold(), row["artist"].strip().casefold())
    return any(
        credits == ((saved[f"title_{lang}"] or "").strip().casefold(), (saved[f"artist_{lang}"] or "").strip().casefold())
        for lang in ("en", "ko")
    )


def collect_official_playlist(client, job_name, start, end, *, as_of):
    from hype_db import connect, reference_period_for_date

    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first.weekday() != 4 or last.weekday() != 3 or (last - first).days != 6:
        raise ValueError("Expected a Friday–Thursday YouTube chart period")
    if not 1 <= (as_of - last).days <= 7:
        raise ValueError(f"The undated live playlist cannot verify a historical or future week ending {end}")

    target_period = reference_period_for_date(job_name, end)
    with connect(read_only=True) as conn:
        previous = conn.execute(
            """WITH previous AS (
                   SELECT MAX(reference_period) AS period FROM playlist_order
                   WHERE service='ytmusic' AND job_name=%s AND source_variant='default'
                     AND reference_period LIKE '____-W__' AND reference_period < %s
               )
               SELECT p.reference_period, p.rank_order, p.song_id, r.related_song_id AS official_audio_id,
                      t.title_en, t.artist_en, t.title_ko, t.artist_ko
               FROM playlist_order p JOIN previous ON p.reference_period=previous.period
               LEFT JOIN track_list t ON t.service=p.service AND t.song_id=p.song_id
               LEFT JOIN source_song_relations r ON r.service=p.service AND r.source_song_id=p.song_id
                    AND r.related_service='ytmusic' AND r.relation_type='youtube_charts_atv_external_video_id'
               WHERE p.service='ytmusic' AND p.job_name=%s AND p.source_variant='default'
               ORDER BY p.rank_order""",
            (job_name, target_period, job_name),
        ).fetchall()
    if [r["rank_order"] for r in previous] != list(range(1, 101)) or any(not r["song_id"] for r in previous):
        raise ValueError(f"Cannot compare {target_period} without a complete previous weekly chart (ranks 1–100)")

    rows = official_playlist_rows(client)
    previous_period = previous[0]["reference_period"]
    changed = sum(not _same_ranked_song(row, saved) for row, saved in zip(rows, previous, strict=True))
    if not changed:
        raise UnchangedPlaylist(f"All 100 ranks are unchanged from {previous_period}; holding {target_period}")
    for row in rows:
        row.update(chart_period_start=start, chart_period_end=end, collection_method="official_playlist")
    return rows, {"previous_reference_period": previous_period, "compared_ranks": 100, "changed_ranks": changed}


def unavailable_replacement(client, row, cached, limit):
    """A read error must abort before playlist mutation; only confirmed exclusions are held."""
    original = row["original_video_id"]
    manual = cached.get("status") == "manual_override"
    held = dict(mapping_status="failed", mapping_reason=HELD, resolved_video_id="", mapping_score=0.0)
    if not client or not original:
        return held

    def player(video_id):
        payload = _read_metadata_with_retry(client.get_song, video_id)
        state = payload.get("playabilityStatus", {}).get("status")
        details = payload.get("videoDetails") or {}
        if (
            state not in {"OK", "UNPLAYABLE"}
            or (details and details.get("videoId") != video_id)
            or (state == "OK" and not details)
        ):
            raise RuntimeError(f"Unable to confirm playability of {video_id}")
        return state, details

    def resolved(video_id, track):
        return dict(
            mapping_status="manual_override" if manual else "resolved_to_song",
            mapping_reason="verified_playable_replacement",
            mapping_score=1.0,
            resolved_video_id=video_id,
            resolved_title=track.get("title") or row["original_title"],
            resolved_artist=", ".join(a["name"] for a in track.get("artists", []))
            or row["original_artist_or_channel"],
            resolved_album=(track.get("album") or {}).get("name") or row.get("album", ""),
        )

    target = cached.get("video_id")
    if manual:
        return resolved(target, {}) if target and player(target)[0] == "OK" else held
    source_state, source = player(original)
    if source_state == "OK":
        return {
            **resolved(original, {}),
            "mapping_status": "already_song",
            "mapping_reason": "source_player_ok",
        }
    artist_ids = set(row.get("artist_ids") or [])
    source_artist = row["original_artist_or_channel"]
    source_channel = (
        source.get("channelId") if _key(source.get("author") or "") == _key(source_artist) else None
    )
    source_title = row["original_title"]
    length = int(source.get("lengthSeconds") or row.get("duration_seconds_original") or 0)

    def equivalent(video_id):
        state, details = player(video_id)
        if state != "OK" or not length or abs(length - int(details.get("lengthSeconds") or 0)) > 2:
            return None
        # A disabled song may have no watch queue at all. Its exact player
        # channel can still verify another recording on that same channel.
        same_channel = source_channel and source_channel == details.get("channelId")
        if (
            same_channel
            and _key(source_title) == _key(source.get("title") or "") == _key(details.get("title") or "")
            and _key(source_artist) == _key(details.get("author") or "")
        ):
            return resolved(video_id, {})
        if artist_ids:
            watch = _read_metadata_with_retry(client.get_watch_playlist, videoId=video_id, limit=3)
            for track in watch["tracks"]:
                if (
                    track.get("videoId") == video_id
                    and _key(track.get("title") or "") == _key(source_title)
                    and {a.get("id") for a in track.get("artists", [])} == artist_ids
                    and (
                        not row.get("album")
                        or _key(row["album"]) == _key((track.get("album") or {}).get("name", ""))
                    )
                ):
                    return resolved(video_id, track)
        return None

    seen = {original}
    if target and target not in seen:
        seen.add(target)
        match = equivalent(target)
        if match:
            return match
    query = row["original_title"] + " " + row["original_artist_or_channel"]
    for kind in ("songs", "videos"):
        results = client.search(query, filter=kind, limit=limit)
        for result in results[:limit]:
            video_id = result.get("videoId")
            if not video_id or video_id in seen:
                continue
            seen.add(video_id)
            candidate_ids = {a.get("id") for a in result.get("artists") or []}
            names = ", ".join(a.get("name", "") for a in result.get("artists") or [])
            if not candidate_ids.intersection(artist_ids | {source_channel}) and _key(names) != _key(
                source_artist
            ):
                continue
            match = equivalent(video_id)
            if match:
                return match
    return held
