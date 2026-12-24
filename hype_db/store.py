from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from psycopg2 import InterfaceError, OperationalError

from hype_db.common import (
    MATCHED_STATUSES,
    _move_playlist_slot,
    clean_track_title,
    compact_metadata_key,
    feature_signature,
    has_feature_mismatch,
    has_version_mismatch,
    infer_album_id,
    legacy_to_job_name,
    match_method_for_status,
    melon_dj_jobs,
    metadata_key,
    normalize_song_id,
    normalize_source_variant,
    normalize_text,
    normalized_service,
    reference_period_for_date,
    require_job_name,
    row_dict,
    stable_uid,
    strip_parens_from_title,
    utc_now_iso,
)
from hype_db.schema import Database, connect

LOG = logging.getLogger("hype_db")
__all__ = [
    "find_track_by_service_song",
    "find_track_by_video",
    "find_track_by_metadata",
    "manual_override",
    "ensure_track",
    "record_conflict",
    "upsert_track_list_metadata",
    "track_list_metadata_params",
    "metadata_lookup_params",
    "upsert_metadata_lookup",
    "resolve_track_uid",
    "upsert_track_match",
    "start_match_run",
    "record_match_attempt",
    "record_match_candidates",
    "cleanup_old_attempts_and_candidates",
    "get_expected_track_count",
    "persist_crawled_tracks",
    "persist_crawl_run",
    "record_source_song_relation",
    "consolidate_source_song_relation",
    "repair_source_song_relations",
    "record_playlist_update",
    "append_playlist_update_evidence",
    "claim_playlist_update_recovery",
    "finish_playlist_update",
    "get_playlist_update_run",
    "get_pending_playlist_recovery",
    "get_last_verified_playlist",
    "get_bulk_cached_matches",
]

YOUTUBE_ATV_RELATION = "youtube_charts_atv_external_video_id"
PLAYLIST_UPDATE_STATUSES = {
    "running",
    "published",
    "skipped_current",
    "verification_failed",
    "mutation_failed",
    "restored",
    "recovery_required",
}
ACTIVE_PLAYLIST_UPDATE_STATUSES = {
    "running",
    "mutation_failed",
    "recovery_required",
}
PLAYLIST_EVIDENCE_PHASES = {"publish", "restore", "reconcile", "reconcile_tail"}
PLAYLIST_EVIDENCE_OPERATIONS = {"remove", "add", "move", "move_batch", "observe", "finalize"}
PLAYLIST_EVIDENCE_STATES = {"intent", "ack", "ambiguous", "verified"}

_UPSERT_PLATFORM_SONG_ID_SQL = """
    INSERT INTO platform_song_ids(service, song_id, track_uid)
    VALUES (%s, %s, %s)
    ON CONFLICT(service, song_id) DO UPDATE SET
        track_uid = excluded.track_uid
    WHERE platform_song_ids.track_uid IS DISTINCT FROM excluded.track_uid
"""

_INSERT_TRACK_LIST_SQL = """
    INSERT INTO track_list(
        service, song_id, album_id, title_ko, artist_ko, album_ko,
        title_en, artist_en, album_en, artwork_url
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_UPSERT_TRACK_LIST_SQL = _INSERT_TRACK_LIST_SQL + """
    ON CONFLICT(service, song_id) DO UPDATE SET
        album_id = COALESCE(NULLIF(excluded.album_id, ''), track_list.album_id),
        title_ko = COALESCE(NULLIF(excluded.title_ko, ''), track_list.title_ko),
        artist_ko = COALESCE(NULLIF(excluded.artist_ko, ''), track_list.artist_ko),
        album_ko = COALESCE(NULLIF(excluded.album_ko, ''), track_list.album_ko),
        title_en = COALESCE(NULLIF(excluded.title_en, ''), track_list.title_en),
        artist_en = COALESCE(NULLIF(excluded.artist_en, ''), track_list.artist_en),
        album_en = COALESCE(NULLIF(excluded.album_en, ''), track_list.album_en),
        artwork_url = COALESCE(NULLIF(excluded.artwork_url, ''), track_list.artwork_url)
    WHERE (
        track_list.album_id, track_list.title_ko, track_list.artist_ko, track_list.album_ko,
        track_list.title_en, track_list.artist_en, track_list.album_en, track_list.artwork_url
    ) IS DISTINCT FROM (
        COALESCE(NULLIF(excluded.album_id, ''), track_list.album_id),
        COALESCE(NULLIF(excluded.title_ko, ''), track_list.title_ko),
        COALESCE(NULLIF(excluded.artist_ko, ''), track_list.artist_ko),
        COALESCE(NULLIF(excluded.album_ko, ''), track_list.album_ko),
        COALESCE(NULLIF(excluded.title_en, ''), track_list.title_en),
        COALESCE(NULLIF(excluded.artist_en, ''), track_list.artist_en),
        COALESCE(NULLIF(excluded.album_en, ''), track_list.album_en),
        COALESCE(NULLIF(excluded.artwork_url, ''), track_list.artwork_url)
    )
"""


def _yt_metadata_verified_key(video_id: str, title: str, artist: str, album: str) -> str:
    payload = json.dumps(
        [str(video_id or ""), str(title or ""), str(artist or ""), str(album or "")],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def find_track_by_service_song(conn: Database, service: str, song_id: str) -> str | None:
    if not service or not song_id:
        return None
    row = conn.execute(
        "SELECT track_uid FROM platform_song_ids WHERE service = %s AND song_id = %s",
        (normalized_service(service), song_id),
    ).fetchone()
    return row["track_uid"] if row else None


def find_track_by_video(conn: Database, video_id: str | None) -> str | None:
    if not video_id:
        return None
    row = conn.execute("SELECT track_uid FROM yt_video_ids WHERE video_id = %s", (video_id,)).fetchone()
    return row["track_uid"] if row else None


def find_track_by_metadata(conn: Database, title: str, artist: str, album: str = "") -> str | None:
    keys = [metadata_key(title, artist, album), compact_metadata_key(title, artist)]
    # Fallback 1: strip performance variant suffixes (Live, MV, Acoustic …)
    # e.g. '소문의 낙원 (Live)' → '소문의 낙원'
    cleaned = clean_track_title(title)
    if cleaned != title:
        keys.append(compact_metadata_key(cleaned, artist))
        if album:
            keys.append(metadata_key(cleaned, artist, album))
    # Fallback 2: strip ALL parenthetical content from the *query* title
    # e.g. 'KISS KISS KISS' matches index key for 'KISS KISS KISS (Prod. by Hukky Shibaseki)'
    stripped_title = strip_parens_from_title(title)
    if stripped_title != title and stripped_title != cleaned:
        keys.append(compact_metadata_key(stripped_title, artist))
        if album:
            keys.append(metadata_key(stripped_title, artist, album))
    # Fallback 3: strip parenthetical content from the *artist*
    # e.g. Melon stores 'LE SSERAFIM (르세라핌)' — strip → 'LE SSERAFIM'
    # which matches Apple's existing 'boompala|le sserafim' index key.
    stripped_artist = strip_parens_from_title(artist)
    if stripped_artist != artist:
        keys.append(compact_metadata_key(title, stripped_artist))
        keys.append(compact_metadata_key(cleaned, stripped_artist))
        if album:
            keys.append(metadata_key(title, stripped_artist, album))
    owners = _metadata_owners(conn, keys)
    return next((owners[key] for key in keys if key in owners), None)


def manual_override(conn: Database, service: str, song_id: str) -> Mapping[str, Any] | None:
    if not service or not song_id:
        return None
    return conn.execute(
        "SELECT * FROM manual_overrides WHERE service = %s AND song_id = %s",
        (normalized_service(service), song_id),
    ).fetchone()


def _canonical_track_values(
    existing: Any,
    *,
    video_id: str | None,
    yt_title: str = "",
    yt_artist: str = "",
    yt_album: str = "",
    allow_switch: bool = False,
) -> tuple[str | None, str, str, str, bool]:
    current = dict(existing) if existing else {}
    current_video = str(current.get("canonical_yt_video_id") or "")
    incoming_video = str(video_id or "")
    unsupported_change = bool(
        current_video and incoming_video and current_video != incoming_video and not allow_switch
    )
    if unsupported_change:
        return (
            current_video,
            str(current.get("yt_title") or ""),
            str(current.get("yt_artist") or ""),
            str(current.get("yt_album") or ""),
            False,
        )

    effective_video = incoming_video or current_video or None
    switching = bool(current_video and incoming_video and current_video != incoming_video)
    if switching:
        return effective_video, str(yt_title or ""), str(yt_artist or ""), str(yt_album or ""), True
    return (
        effective_video,
        str(yt_title or current.get("yt_title") or ""),
        str(yt_artist or current.get("yt_artist") or ""),
        str(yt_album or current.get("yt_album") or ""),
        True,
    )


def _rows_by_in(conn, sql_prefix, values, params_prefix=(), *, suffix=""):
    values = list(dict.fromkeys(values))
    for start in range(0, len(values), 500):
        chunk = values[start:start + 500]
        placeholders = ",".join("%s" for _ in chunk)
        yield from conn.execute(f"{sql_prefix} ({placeholders}){suffix}", (*params_prefix, *chunk)).fetchall()


def _manual_overrides(conn, service, song_ids):
    sql = "SELECT * FROM manual_overrides WHERE service = %s AND song_id IN"
    return {row["song_id"]: dict(row) for row in _rows_by_in(conn, sql, song_ids, (service,))}


def _metadata_owners(conn, keys):
    sql = "SELECT lookup_key, track_uid FROM metadata_lookup_index WHERE lookup_key IN"
    return {row["lookup_key"]: row["track_uid"] for row in _rows_by_in(conn, sql, keys)}


def _song_owners(conn, service, song_ids):
    sql = "SELECT song_id, track_uid FROM platform_song_ids WHERE service = %s AND song_id IN"
    return {row["song_id"]: row["track_uid"] for row in _rows_by_in(conn, sql, song_ids, (service,))}


def _video_owners(conn, video_ids):
    sql = "SELECT video_id, track_uid FROM yt_video_ids WHERE video_id IN"
    return {row["video_id"]: row["track_uid"] for row in _rows_by_in(conn, sql, video_ids)}


def _track_bindings(conn, service, song_ids, video_ids=(), lookup_uids=()):
    overrides = _manual_overrides(conn, service, song_ids)
    songs = _song_owners(conn, service, song_ids)
    videos = [ov["canonical_yt_video_id"] for ov in overrides.values()
              if str(ov["action"]).lower() == "set_canonical" and ov.get("canonical_yt_video_id")]
    owners = _video_owners(conn, [*video_ids, *videos])
    uids = set(songs.values()) | set(owners.values()) | set(lookup_uids)
    uids.update(ov["target_track_uid"] for ov in overrides.values() if ov.get("target_track_uid"))
    sql = "SELECT * FROM tracks WHERE track_uid IN"
    tracks = {row["track_uid"]: dict(row) for row in _rows_by_in(conn, sql, uids)}
    return overrides, songs, owners, tracks


def _sync_canonical_video_flags(conn: Any, track_uids: Iterable[str]) -> dict[str, str]:
    """Make each touched UID's video flags match its persisted canonical ID."""
    uids = list(dict.fromkeys(str(uid) for uid in track_uids if uid))
    if not uids:
        return {}
    sql = "SELECT track_uid, canonical_yt_video_id FROM tracks WHERE track_uid IN"
    claims: dict[str, str] = {}
    for row in _rows_by_in(conn, sql, uids):
        uid, video_id = row["track_uid"], row["canonical_yt_video_id"]
        if not video_id:
            continue
        other_uid = claims.setdefault(video_id, uid)
        if other_uid != uid:
            raise ValueError(
                f"Canonical video {video_id} is claimed by multiple tracks"
            )

    def check_owners():
        for video_id, owner in _video_owners(conn, claims).items():
            if owner != claims[video_id]:
                raise ValueError(f"Canonical video {video_id} is already owned by another track")

    if claims:
        check_owners()
        conn.execute(
            """
            INSERT INTO yt_video_ids(video_id, track_uid, is_canonical)
            SELECT canonical_yt_video_id, track_uid, 1 FROM tracks
            WHERE track_uid = ANY(%s) AND canonical_yt_video_id <> ''
            ON CONFLICT(video_id) DO UPDATE SET is_canonical = 1
            WHERE yt_video_ids.track_uid = excluded.track_uid AND yt_video_ids.is_canonical <> 1
            """,
            (uids,),
        )
        # A concurrent insert can win between the owner check and this upsert.
        check_owners()

    conn.execute(
        """
        UPDATE yt_video_ids AS v SET is_canonical = 0
        FROM tracks AS t
        WHERE t.track_uid = v.track_uid AND t.track_uid = ANY(%s)
          AND v.is_canonical <> 0 AND v.video_id IS DISTINCT FROM t.canonical_yt_video_id
        """,
        (uids,),
    )
    return {uid: video for video, uid in claims.items()}


_UPSERT_TRACK_SQL = """
INSERT INTO tracks (
    track_uid, canonical_yt_video_id, yt_title, yt_artist, yt_album,
    match_status, best_score, created_at, updated_at
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT(track_uid) DO UPDATE SET
    canonical_yt_video_id = COALESCE(tracks.canonical_yt_video_id, excluded.canonical_yt_video_id),
    yt_title = CASE
        WHEN tracks.canonical_yt_video_id IS NULL
          OR tracks.canonical_yt_video_id = excluded.canonical_yt_video_id
        THEN COALESCE(NULLIF(excluded.yt_title, ''), tracks.yt_title)
        ELSE tracks.yt_title
    END,
    yt_artist = CASE
        WHEN tracks.canonical_yt_video_id IS NULL
          OR tracks.canonical_yt_video_id = excluded.canonical_yt_video_id
        THEN COALESCE(NULLIF(excluded.yt_artist, ''), tracks.yt_artist)
        ELSE tracks.yt_artist
    END,
    yt_album = CASE
        WHEN tracks.canonical_yt_video_id IS NULL
          OR tracks.canonical_yt_video_id = excluded.canonical_yt_video_id
        THEN COALESCE(NULLIF(excluded.yt_album, ''), tracks.yt_album)
        ELSE tracks.yt_album
    END,
    match_status = CASE
        WHEN (tracks.canonical_yt_video_id IS NULL
              OR tracks.canonical_yt_video_id = excluded.canonical_yt_video_id)
         AND excluded.match_status != 'failed' THEN excluded.match_status
        ELSE tracks.match_status
    END,
    best_score = CASE
        WHEN (tracks.canonical_yt_video_id IS NULL
              OR tracks.canonical_yt_video_id = excluded.canonical_yt_video_id)
         AND COALESCE(excluded.best_score, 0) >= COALESCE(tracks.best_score, 0)
        THEN COALESCE(excluded.best_score, 0)
        ELSE COALESCE(tracks.best_score, 0)
    END,
    updated_at = CASE
        WHEN tracks.canonical_yt_video_id IS NULL
          OR tracks.canonical_yt_video_id = excluded.canonical_yt_video_id
        THEN excluded.updated_at
        ELSE tracks.updated_at
    END
"""


def ensure_track(
    conn: Database,
    *,
    track_uid: str,
    video_id: str | None = None,
    yt_title: str = "",
    yt_artist: str = "",
    yt_album: str = "",
    status: str = "unmatched",
    score: float = 0.0,
) -> str:
    now = utc_now_iso()
    existing = conn.execute(
        """
        SELECT canonical_yt_video_id, yt_title, yt_artist, yt_album,
               match_status, best_score
        FROM tracks WHERE track_uid = %s
        """,
        (track_uid,),
    ).fetchone()
    effective_video, yt_title, yt_artist, yt_album, identity_supported = _canonical_track_values(
        existing,
        video_id=video_id,
        yt_title=yt_title,
        yt_artist=yt_artist,
        yt_album=yt_album,
    )
    persisted_status = status
    persisted_score = score
    if existing and not identity_supported:
        persisted_status = str(existing["match_status"] or status)
        persisted_score = float(existing["best_score"] or 0)
    conn.execute(
        _UPSERT_TRACK_SQL,
        (
            track_uid, effective_video, yt_title, yt_artist, yt_album,
            persisted_status, persisted_score, now, now,
        ),
    )
    _sync_canonical_video_flags(conn, [track_uid])
    return track_uid


def record_conflict(
    conn: Database,
    *,
    service: str,
    song_id: str,
    existing_track_uid: str | None,
    incoming_track_uid: str | None,
    existing_video_id: str | None,
    incoming_video_id: str | None,
    reason: str,
    payload: dict[str, Any] | None = None,
) -> None:
    seed = "|".join(
        [
            normalized_service(service),
            song_id,
            existing_video_id or "",
            incoming_video_id or "",
            reason,
        ]
    )
    now = utc_now_iso()
    payload = payload or {}
    conn.execute(
        """
        INSERT INTO review_conflicts(
            conflict_id, service, song_id, job_name, source_variant, reference_period, title, artist,
            album, query, score, source_file, existing_track_uid, incoming_track_uid,
            existing_video_id, incoming_video_id, reason, created_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (conflict_id) DO NOTHING
        """,
        (
            hashlib.sha1(seed.encode("utf-8")).hexdigest(),
            normalized_service(service),
            song_id,
            payload.get("job_name") or legacy_to_job_name(payload.get("playlist_name") or payload.get("chart_type") or ""),
            normalize_source_variant(payload.get("source_variant")),
            reference_period_for_date(
                payload.get("job_name") or legacy_to_job_name(payload.get("playlist_name") or payload.get("chart_type") or ""),
                payload.get("reference_period") or payload.get("chart_period") or payload.get("extracted_at") or payload.get("crawl_time") or "",
            ),
            payload.get("title") or payload.get("title_ko") or payload.get("title_en") or "",
            payload.get("artist") or payload.get("artist_ko") or payload.get("artist_en") or "",
            payload.get("album") or payload.get("album_ko") or payload.get("album_en") or "",
            payload.get("query") or "",
            float(payload.get("score") or 0),
            payload.get("source_file") or "",
            existing_track_uid,
            incoming_track_uid,
            existing_video_id,
            incoming_video_id,
            reason,
            now,
        ),
    )


def upsert_track_list_metadata(
    conn: Database,
    *,
    service: str,
    song_id: str,
    track_uid: str,
    row: dict[str, Any],
    locale: str = "",
    bind_source_id: bool = True,
) -> None:
    if bind_source_id:
        conn.execute(
            _UPSERT_PLATFORM_SONG_ID_SQL,
            (normalized_service(service), song_id, track_uid),
        )
    conn.execute(
        _UPSERT_TRACK_LIST_SQL,
        track_list_metadata_params(service=service, song_id=song_id, row=row, locale=locale),
    )


def _localized_track_fields(
    *,
    service: str,
    row: dict[str, Any],
    locale: str = "",
) -> tuple[str, str, str, str, str, str]:
    service = normalized_service(service)
    source_locale = str(row.get("locale") or locale or "").strip().lower()
    if not source_locale:
        source_locale = "ko" if service == "melon" else "en"

    title = str(row.get("title") or "").strip()
    artist = str(row.get("artist") or "").strip()
    album = str(row.get("album") or "").strip()
    title_ko = str(row.get("title_ko") or "").strip()
    artist_ko = str(row.get("artist_ko") or "").strip()
    album_ko = str(row.get("album_ko") or "").strip()
    title_en = str(row.get("title_en") or "").strip()
    artist_en = str(row.get("artist_en") or "").strip()
    album_en = str(row.get("album_en") or "").strip()

    if source_locale.startswith("ko"):
        title_ko = title_ko or title
        artist_ko = artist_ko or artist
        album_ko = album_ko or album
    elif source_locale.startswith("en"):
        title_en = title_en or title
        artist_en = artist_en or artist
        album_en = album_en or album

    return title_ko, artist_ko, album_ko, title_en, artist_en, album_en


def track_list_metadata_params(
    *,
    service: str,
    song_id: str,
    row: dict[str, Any],
    locale: str = "",
) -> tuple[Any, ...]:
    service = normalized_service(service)
    title_ko, artist_ko, album_ko, title_en, artist_en, album_en = _localized_track_fields(
        service=service,
        row=row,
        locale=locale,
    )
    return (
        service,
        song_id,
        infer_album_id(service, row),
        title_ko,
        artist_ko,
        album_ko,
        title_en,
        artist_en,
        album_en,
        str(row.get("artwork_url") or "").strip(),
    )


def _metadata_variants(row: dict[str, Any]) -> list[tuple[str, str, str]]:
    candidates = [
        (row.get("title"), row.get("artist"), row.get("album")),
        (row.get("title_en"), row.get("artist_en"), row.get("album_en")),
        (row.get("title_ko"), row.get("artist_ko"), row.get("album_ko")),
    ]
    variants: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for title, artist, album in candidates:
        if not title or not artist:
            continue
        variant = (str(title).strip(), str(artist).strip(), str(album or "").strip())
        normalized = tuple(normalize_text(value) for value in variant)
        if normalized in seen:
            continue
        seen.add(normalized)
        variants.append(variant)
    return variants


def _metadata_lookup_key_scores(row: dict[str, Any], score: float) -> list[tuple[str, float]]:
    key_scores: dict[str, float] = {}
    for title, artist, album in _metadata_variants(row):
        full_key = metadata_key(title, artist, album)
        compact_key = compact_metadata_key(title, artist)
        key_score_pairs = [(full_key, score)]
        if compact_key != full_key:
            key_score_pairs.append((compact_key, score * 0.8))
        stripped_title = strip_parens_from_title(title)
        if stripped_title != title and stripped_title:
            stripped_full_key = metadata_key(stripped_title, artist, album)
            stripped_compact_key = compact_metadata_key(stripped_title, artist)
            key_score_pairs.append((stripped_compact_key, score * 0.6))
            if stripped_full_key != stripped_compact_key:
                key_score_pairs.append((stripped_full_key, score * 0.6))
        stripped_artist = strip_parens_from_title(artist)
        if stripped_artist != artist and stripped_artist:
            key_score_pairs.append((compact_metadata_key(title, stripped_artist), score * 0.6))
            if stripped_title != title:
                key_score_pairs.append((compact_metadata_key(stripped_title, stripped_artist), score * 0.6))
        for key, effective_score in key_score_pairs:
            if key.strip("|"):
                key_scores[key] = max(key_scores.get(key, 0.0), effective_score)
    return list(key_scores.items())


def metadata_lookup_params(*, track_uid: str, row: dict[str, Any], source: str, score: float) -> list[tuple[Any, ...]]:
    return [
        (key, track_uid, source, effective_score)
        for key, effective_score in _metadata_lookup_key_scores(row, score)
    ]


_UPSERT_METADATA_SQL = """
INSERT INTO metadata_lookup_index(lookup_key, track_uid, source, score)
VALUES (%s, %s, %s, %s)
ON CONFLICT(lookup_key) DO UPDATE SET
    track_uid = CASE
        WHEN excluded.score >= metadata_lookup_index.score THEN excluded.track_uid
        ELSE metadata_lookup_index.track_uid
    END,
    source = CASE
        WHEN excluded.score >= metadata_lookup_index.score THEN excluded.source
        ELSE metadata_lookup_index.source
    END,
    score = CASE WHEN excluded.score > metadata_lookup_index.score THEN excluded.score ELSE metadata_lookup_index.score END
"""


def upsert_metadata_lookup(conn: Database, *, track_uid: str, row: dict[str, Any], source: str, score: float) -> None:
    for params in metadata_lookup_params(track_uid=track_uid, row=row, source=source, score=score):
        conn.execute(_UPSERT_METADATA_SQL, params)


def record_source_song_relation(
    conn: Any,
    *,
    service: str,
    source_song_id: str,
    relation_type: str,
    related_service: str,
    related_song_id: str,
    evidence_source: str,
    reference_period: str,
    payload: dict[str, Any] | None = None,
) -> str:
    """Store compact source evidence without silently changing an existing target."""
    service = normalized_service(service)
    related_service = normalized_service(related_service)
    source_song_id = str(source_song_id or "").strip()
    related_song_id = str(related_song_id or "").strip()
    relation_type = str(relation_type or "").strip()
    evidence_source = str(evidence_source or "").strip()
    reference_period = str(reference_period or "").strip()
    if not all((service, source_song_id, relation_type, related_service, related_song_id, evidence_source, reference_period)):
        raise ValueError("A source-song relation requires complete IDs, provenance, and reference period.")
    if relation_type == YOUTUBE_ATV_RELATION:
        video_id_pattern = r"[A-Za-z0-9_-]{11}"
        if not re.fullmatch(video_id_pattern, source_song_id) or not re.fullmatch(video_id_pattern, related_song_id):
            raise ValueError("YouTube Charts ATV relations require valid 11-character video IDs.")

    existing = conn.execute(
        """
        SELECT * FROM source_song_relations
        WHERE service = %s AND source_song_id = %s AND relation_type = %s
        """,
        (service, source_song_id, relation_type),
    ).fetchone()
    if existing and (
        existing["related_service"] != related_service
        or existing["related_song_id"] != related_song_id
    ):
        conflict_payload = dict(payload or {})
        conflict_payload.setdefault("reference_period", reference_period)
        conflict_payload.setdefault("query", evidence_source)
        record_conflict(
            conn,
            service=service,
            song_id=source_song_id,
            existing_track_uid=find_track_by_service_song(conn, service, source_song_id),
            incoming_track_uid=find_track_by_service_song(conn, related_service, related_song_id),
            existing_video_id=str(existing["related_song_id"] or ""),
            incoming_video_id=related_song_id,
            reason="source_song_relation_target_changed",
            payload=conflict_payload,
        )
        return "conflict"

    now = utc_now_iso()
    if existing:
        first_seen = min(
            value
            for value in (str(existing["first_seen_reference_period"] or ""), reference_period)
            if value
        )
        last_seen = max(
            value
            for value in (str(existing["last_seen_reference_period"] or ""), reference_period)
            if value
        )
        if (
            str(existing["evidence_source"] or "") != evidence_source
            or str(existing["first_seen_reference_period"] or "") != first_seen
            or str(existing["last_seen_reference_period"] or "") != last_seen
        ):
            conn.execute(
                """
                UPDATE source_song_relations
                SET evidence_source = %s, first_seen_reference_period = %s,
                    last_seen_reference_period = %s, updated_at = %s
                WHERE service = %s AND source_song_id = %s AND relation_type = %s
                """,
                (
                    evidence_source,
                    first_seen,
                    last_seen,
                    now,
                    service,
                    source_song_id,
                    relation_type,
                ),
            )
        return "confirmed"

    conn.execute(
        """
        INSERT INTO source_song_relations(
            service, source_song_id, relation_type, related_service,
            related_song_id, evidence_source, first_seen_reference_period,
            last_seen_reference_period, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            service,
            source_song_id,
            relation_type,
            related_service,
            related_song_id,
            evidence_source,
            reference_period,
            reference_period,
            now,
        ),
    )
    return "inserted"


def _track_metadata_rows(conn: Any, track_uid: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT tl.*
            FROM platform_song_ids ps
            JOIN track_list tl
              ON tl.service = ps.service
             AND tl.song_id = ps.song_id
            WHERE ps.track_uid = %s
            ORDER BY CASE tl.service WHEN 'apple' THEN 0 WHEN 'melon' THEN 1 ELSE 2 END,
                     tl.song_id
            """,
            (track_uid,),
        ).fetchall()
    ]


def _metadata_rows_equivalent(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Require title, artist, and recording-version agreement across any locale pair."""
    from playlists.sync import similarity

    left_variants = _metadata_variants(left)
    right_variants = _metadata_variants(right)
    if not left_variants or not right_variants:
        return False
    for left_title, left_artist, left_album in left_variants:
        for right_title, right_artist, right_album in right_variants:
            if has_feature_mismatch(left_title, right_title):
                continue
            if has_version_mismatch(left_title, right_title):
                continue
            if left_album and right_album and has_version_mismatch(left_album, right_album):
                continue
            if similarity(left_title, right_title, is_title=True) < 0.55:
                continue
            if similarity(left_artist, right_artist) < 0.55:
                continue
            return True
    return False


def _relation_features_match(
    source_title: str,
    source_artist: str,
    related_title: str,
    related_artist: str,
) -> bool:
    """Accept a feature credit moved between title and artist for a proven relation."""
    source_feature = feature_signature(source_title)
    related_feature = feature_signature(related_title)
    if source_feature == related_feature:
        return True
    if source_feature and related_feature:
        return False

    feature = source_feature or related_feature
    artist = related_artist if source_feature else source_artist
    return bool(feature) and f" {feature} " in f" {normalize_text(artist)} "


def _relation_metadata_matches(
    conn: Any,
    source_uid: str | None,
    related_uid: str | None,
    source_row: dict[str, Any] | None,
    related_row: dict[str, Any] | None = None,
    *,
    source_binding: tuple[str, str] | None = None,
) -> bool:
    from playlists.sync import similarity

    source_rows = [source_row] if source_row else []
    if source_uid:
        source_rows.extend(_track_metadata_rows(conn, source_uid))
    related_rows = [related_row] if related_row else []
    if related_uid:
        related_track = conn.execute(
            "SELECT yt_title AS title, yt_artist AS artist, yt_album AS album FROM tracks WHERE track_uid = %s",
            (related_uid,),
        ).fetchone()
        if related_track:
            related_rows.append(dict(related_track))
        for row in _track_metadata_rows(conn, related_uid):
            if (
                source_uid == related_uid
                and source_binding
                and normalized_service(row.get("service")) == source_binding[0]
                and str(row.get("song_id") or "") == source_binding[1]
            ):
                continue
            related_rows.append(row)
    source_variants = [variant for row in source_rows for variant in _metadata_variants(row)]
    related_variants = [variant for row in related_rows for variant in _metadata_variants(row)]
    if not source_variants or not related_variants:
        return False
    for source_title, source_artist, source_album in source_variants:
        for related_title, related_artist, related_album in related_variants:
            if not _relation_features_match(
                source_title,
                source_artist,
                related_title,
                related_artist,
            ):
                continue
            if has_version_mismatch(source_title, related_title):
                continue
            if source_album and related_album and has_version_mismatch(source_album, related_album):
                continue
            if similarity(source_title, related_title, is_title=True) < 0.55:
                continue
            if source_artist and related_artist and similarity(source_artist, related_artist) < 0.55:
                continue
            return True
    return False


def _relation_manual_status(
    conn: Any,
    *,
    service: str,
    source_song_id: str,
    related_service: str,
    related_song_id: str,
    source_uid: str | None,
    related_uid: str | None,
) -> str:
    direct = [row for row in (
        manual_override(conn, service, source_song_id),
        manual_override(conn, related_service, related_song_id),
    ) if row]
    uids = [uid for uid in (source_uid, related_uid) if uid]
    sql = "SELECT action FROM manual_overrides WHERE target_track_uid IN"
    for override in [*direct, *_rows_by_in(conn, sql, uids)]:
        action = str(override["action"] or "").lower()
        if action in {"block", "manual_blocked"}:
            return "manual_blocked"
        if action == "split":
            return "manual_split"
    for override in direct:
        override_video = str(override["canonical_yt_video_id"] or "")
        override_uid = str(override["target_track_uid"] or "")
        if override_video and override_video != related_song_id:
            return "manual_override_conflict"
        if override_uid and override_uid != str(related_uid or ""):
            return "manual_override_conflict"
    return ""


def _rebuild_track_metadata_lookup(
    conn: Any,
    *,
    winner_uid: str,
    removed_uids: Iterable[str] = (),
    anchor_rows: Iterable[dict[str, Any]] = (),
) -> dict[str, int]:
    affected_uids = list(dict.fromkeys([winner_uid, *[uid for uid in removed_uids if uid]]))
    placeholders = ",".join("%s" for _ in affected_uids)
    conn.execute(
        f"DELETE FROM metadata_lookup_index WHERE track_uid IN ({placeholders})",
        tuple(affected_uids),
    )

    anchors = [row for row in anchor_rows if _metadata_variants(row)]
    if not anchors:
        winner_track = conn.execute(
            "SELECT yt_title AS title, yt_artist AS artist, yt_album AS album FROM tracks WHERE track_uid = %s",
            (winner_uid,),
        ).fetchone()
        if winner_track and _metadata_variants(dict(winner_track)):
            anchors.append(dict(winner_track))
    if not anchors:
        anchors.extend(_track_metadata_rows(conn, winner_uid))

    generated: dict[str, tuple[str, float, dict[str, Any]]] = {}
    for row in _track_metadata_rows(conn, winner_uid):
        if anchors and not any(
            _metadata_rows_equivalent(row, anchor) for anchor in anchors
        ):
            record_conflict(
                conn,
                service=row.get("service") or "unknown",
                song_id=row.get("song_id") or "",
                existing_track_uid=winner_uid,
                incoming_track_uid=winner_uid,
                existing_video_id=None,
                incoming_video_id=None,
                reason="metadata_lookup_rebuild_row_mismatch",
                payload=row,
            )
            continue
        source = f"track_list:{normalized_service(row.get('service'))}"
        for key, score in _metadata_lookup_key_scores(row, 1.0):
            current = generated.get(key)
            if not current or score > current[1]:
                generated[key] = (source, score, row)

    inserted = 0
    conflicts = 0
    for key, (source, score, row) in generated.items():
        owner = conn.execute(
            "SELECT track_uid FROM metadata_lookup_index WHERE lookup_key = %s",
            (key,),
        ).fetchone()
        if owner and owner["track_uid"] != winner_uid:
            record_conflict(
                conn,
                service=row.get("service") or "unknown",
                song_id=row.get("song_id") or "",
                existing_track_uid=owner["track_uid"],
                incoming_track_uid=winner_uid,
                existing_video_id=None,
                incoming_video_id=None,
                reason="metadata_lookup_key_owned_by_unrelated_track",
                payload={
                    **row,
                    "query": key,
                    "score": score,
                },
            )
            conflicts += 1
            continue
        conn.execute(
            """
            INSERT INTO metadata_lookup_index(lookup_key, track_uid, source, score)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(lookup_key) DO UPDATE SET
                track_uid = excluded.track_uid,
                source = excluded.source,
                score = excluded.score
            """,
            (key, winner_uid, source, score),
        )
        inserted += 1
    return {"lookup_keys": inserted, "lookup_conflicts": conflicts}


def _merge_track_uids(
    conn: Any,
    *,
    loser_uid: str,
    winner_uid: str,
    canonical_video: str,
    dry_run: bool = False,
    anchor_rows: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    if loser_uid == winner_uid:
        return {"merged": 0, "winner_uid": winner_uid, "loser_uid": loser_uid}
    if dry_run:
        return {"merged": 1, "winner_uid": winner_uid, "loser_uid": loser_uid}

    now = utc_now_iso()
    conn.execute("UPDATE platform_song_ids SET track_uid = %s WHERE track_uid = %s", (winner_uid, loser_uid))
    conn.execute("UPDATE match_attempts SET track_uid = %s WHERE track_uid = %s", (winner_uid, loser_uid))
    conn.execute(
        """
        UPDATE manual_overrides
        SET target_track_uid = %s
        WHERE target_track_uid = %s AND action NOT IN ('block', 'split', 'manual_blocked')
        """,
        (winner_uid, loser_uid),
    )
    conn.execute("UPDATE yt_video_ids SET track_uid = %s WHERE track_uid = %s", (winner_uid, loser_uid))
    conn.execute(
        "UPDATE yt_video_ids SET is_canonical = CASE WHEN video_id = %s THEN 1 ELSE 0 END WHERE track_uid = %s",
        (canonical_video, winner_uid),
    )
    conn.execute(
        """
        INSERT INTO yt_video_ids(video_id, track_uid, is_canonical)
        VALUES (%s, %s, 1)
        ON CONFLICT(video_id) DO UPDATE SET track_uid = excluded.track_uid, is_canonical = 1
        """,
        (canonical_video, winner_uid),
    )
    conn.execute(
        "UPDATE tracks SET canonical_yt_video_id = %s, updated_at = %s WHERE track_uid = %s",
        (canonical_video, now, winner_uid),
    )
    lookup_stats = _rebuild_track_metadata_lookup(
        conn,
        winner_uid=winner_uid,
        removed_uids=(loser_uid,),
        anchor_rows=anchor_rows,
    )
    conn.execute("DELETE FROM tracks WHERE track_uid = %s", (loser_uid,))
    return {
        "merged": 1,
        "winner_uid": winner_uid,
        "loser_uid": loser_uid,
        **lookup_stats,
    }


def _invalidate_ytmusic_song_translation(conn: Any, video_id: str) -> None:
    """Drop only the source-video localization that a verified ATV link supersedes."""
    conn.execute("DELETE FROM ytmusic_song_translations WHERE video_id = %s", (video_id,))


def _is_trusted_charts_relation_row(
    row: dict[str, Any] | None,
    source_song_id: str,
    related_song_id: str,
) -> bool:
    if not row or str(row.get("source") or "") != "youtube_charts_weekly_browse_api":
        return False
    row_source_id = str(row.get("song_id") or row.get("original_video_id") or "")
    return (
        row_source_id == source_song_id
        and str(row.get("atv_external_video_id") or "") == related_song_id
    )


def _refresh_trusted_chart_source_metadata(
    conn: Any,
    *,
    service: str,
    source_song_id: str,
    source_uid: str | None,
    source_row: dict[str, Any],
) -> bool:
    """Refresh one proven Charts source row, including an explicit empty album."""
    columns = (
        "album_id",
        "title_ko",
        "artist_ko",
        "album_ko",
        "title_en",
        "artist_en",
        "album_en",
        "artwork_url",
    )
    incoming = track_list_metadata_params(
        service=service,
        song_id=source_song_id,
        row=source_row,
    )[2:]
    current = conn.execute(
        f"SELECT {', '.join(columns)} FROM track_list WHERE service = %s AND song_id = %s",
        (service, source_song_id),
    ).fetchone()
    if not current:
        upsert_track_list_metadata(
            conn,
            service=service,
            song_id=source_song_id,
            track_uid=source_uid or stable_uid(f"{service}:{source_song_id}"),
            row=source_row,
            bind_source_id=False,
        )
        return True

    values = {
        column: str(current[column] or "")
        for column in columns
    }
    for column, value in zip(columns, incoming):
        value = str(value or "")
        if value:
            values[column] = value
    if not any(str(source_row.get(key) or "").strip() for key in ("album", "album_ko", "album_en")):
        values["album_ko"] = ""
        values["album_en"] = ""
        if not str(source_row.get("album_id") or "").strip():
            values["album_id"] = ""

    if all(values[column] == str(current[column] or "") for column in columns):
        return False
    conn.execute(
        f"UPDATE track_list SET {', '.join(f'{column} = %s' for column in columns)} "
        "WHERE service = %s AND song_id = %s",
        (*[values[column] for column in columns], service, source_song_id),
    )
    return True


def consolidate_source_song_relation(
    conn: Any,
    *,
    service: str,
    source_song_id: str,
    relation_type: str,
    related_service: str,
    related_song_id: str,
    source_row: dict[str, Any] | None = None,
    related_row: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    service = normalized_service(service)
    related_service = normalized_service(related_service)
    source_song_id = str(source_song_id or "").strip()
    related_song_id = str(related_song_id or "").strip()
    if relation_type != YOUTUBE_ATV_RELATION or service != "ytmusic" or related_service != "ytmusic":
        return {"status": "unsupported_relation"}
    video_id_pattern = r"[A-Za-z0-9_-]{11}"
    if not re.fullmatch(video_id_pattern, source_song_id) or not re.fullmatch(video_id_pattern, related_song_id):
        return {"status": "unsupported_relation"}

    evidence = conn.execute(
        """
        SELECT related_service, related_song_id, evidence_source
        FROM source_song_relations
        WHERE service = %s AND source_song_id = %s AND relation_type = %s
        """,
        (service, source_song_id, relation_type),
    ).fetchone()
    trusted_charts_source = _is_trusted_charts_relation_row(
        source_row,
        source_song_id,
        related_song_id,
    )
    trusted_dry_run_evidence = dry_run and trusted_charts_source
    if not trusted_dry_run_evidence and (
        not evidence
        or normalized_service(evidence["related_service"]) != related_service
        or str(evidence["related_song_id"] or "") != related_song_id
        or not str(evidence["evidence_source"] or "").strip()
    ):
        return {"status": "unsupported_relation"}

    def reject(
        status: str,
        reason: str,
        *,
        existing_uid: str | None,
        incoming_uid: str | None,
        existing_video: str | None,
    ) -> dict[str, Any]:
        if not dry_run:
            record_conflict(
                conn,
                service=service,
                song_id=source_song_id,
                existing_track_uid=existing_uid,
                incoming_track_uid=incoming_uid,
                existing_video_id=existing_video,
                incoming_video_id=related_song_id,
                reason=reason,
                payload=source_row,
            )
        return {"status": status, "winner_uid": incoming_uid, "loser_uid": existing_uid}

    song_ids = (source_song_id, related_song_id)
    bindings = _song_owners(conn, service, song_ids)
    videos = {row["video_id"]: row for row in _rows_by_in(
        conn, "SELECT video_id, track_uid, is_canonical FROM yt_video_ids WHERE video_id IN", song_ids,
    )}
    source_binding, related_binding = bindings.get(source_song_id), bindings.get(related_song_id)
    source_video, related_video = videos.get(source_song_id), videos.get(related_song_id)
    source_uid = source_binding or (source_video["track_uid"] if source_video else None)
    related_by_video = related_video["track_uid"] if related_video else None
    if related_binding and related_by_video and related_binding != related_by_video:
        return reject(
            "metadata_conflict",
            "related_song_id_binding_conflict",
            existing_uid=related_binding,
            incoming_uid=related_by_video,
            existing_video=related_song_id,
        )
    related_uid = related_by_video or related_binding

    manual_status = _relation_manual_status(
        conn,
        service=service,
        source_song_id=source_song_id,
        related_service=related_service,
        related_song_id=related_song_id,
        source_uid=source_uid,
        related_uid=related_uid,
    )
    if manual_status:
        if manual_status == "manual_override_conflict":
            source_track = (
                conn.execute(
                    "SELECT canonical_yt_video_id FROM tracks WHERE track_uid = %s",
                    (source_uid,),
                ).fetchone()
                if source_uid else None
            )
            return reject(
                manual_status,
                "source_relation_conflicts_with_manual_override",
                existing_uid=source_uid,
                incoming_uid=related_uid,
                existing_video=(source_track["canonical_yt_video_id"] if source_track else None),
            )
        return {"status": manual_status, "winner_uid": related_uid, "loser_uid": source_uid}

    related_track = None
    related_canonical = ""
    if related_uid:
        related_track = conn.execute(
            "SELECT * FROM tracks WHERE track_uid = %s",
            (related_uid,),
        ).fetchone()
        related_canonical = str(related_track["canonical_yt_video_id"] or "") if related_track else ""
        if related_canonical and related_canonical != related_song_id and related_uid != source_uid:
            return reject(
                "metadata_conflict",
                "source_relation_target_is_not_canonical",
                existing_uid=related_uid,
                incoming_uid=related_uid,
                existing_video=related_canonical,
            )

    # A past title shared by both IDs cannot prove that today's recordings match.
    current_pair = trusted_charts_source and related_row is not None
    if not _relation_metadata_matches(
        conn,
        None if current_pair else source_uid,
        None if current_pair else related_uid,
        source_row,
        related_row,
        source_binding=(service, source_song_id),
    ):
        return reject(
            "metadata_conflict",
            "source_song_relation_metadata_mismatch",
            existing_uid=source_uid,
            incoming_uid=related_uid,
            existing_video=source_song_id,
        )

    trusted_source_refresh = current_pair and not dry_run
    source_metadata_changed = bool(
        trusted_source_refresh
        and _refresh_trusted_chart_source_metadata(
            conn,
            service=service,
            source_song_id=source_song_id,
            source_uid=source_uid,
            source_row=source_row,
        )
    )

    already_consistent = bool(
        source_uid
        and source_uid == related_uid
        and source_binding == related_uid
        and related_binding == related_uid
        and source_video
        and source_video["track_uid"] == related_uid
        and int(source_video["is_canonical"] or 0) == (1 if source_song_id == related_song_id else 0)
        and related_video
        and related_video["track_uid"] == related_uid
        and int(related_video["is_canonical"] or 0) == 1
        and related_canonical == related_song_id
    )
    if already_consistent:
        if source_metadata_changed:
            _rebuild_track_metadata_lookup(
                conn,
                winner_uid=related_uid,
                anchor_rows=(related_row, source_row),
            )
        return {"status": "already_linked", "winner_uid": related_uid, "loser_uid": source_uid, "merged": 0}

    if dry_run:
        return {
            "status": "would_link",
            "winner_uid": related_uid or stable_uid(f"yt:{related_song_id}"),
            "loser_uid": source_uid,
        }

    if not related_uid:
        if not related_row:
            return {"status": "metadata_conflict", "winner_uid": None, "loser_uid": source_uid}
        related_uid = stable_uid(f"yt:{related_song_id}")
        metadata = related_row
        ensure_track(
            conn,
            track_uid=related_uid,
            video_id=related_song_id,
            yt_title=str(metadata.get("title_en") or metadata.get("title") or metadata.get("title_ko") or ""),
            yt_artist=str(metadata.get("artist_en") or metadata.get("artist") or metadata.get("artist_ko") or ""),
            yt_album=str(metadata.get("album_en") or metadata.get("album") or metadata.get("album_ko") or ""),
            status="matched",
            score=1.0,
        )
        related_track = conn.execute(
            "SELECT * FROM tracks WHERE track_uid = %s",
            (related_uid,),
        ).fetchone()

    anchor_rows = [related_row] if related_row and _metadata_variants(related_row) else []
    if trusted_source_refresh and source_row and _metadata_variants(source_row):
        anchor_rows.append(source_row)
    if not anchor_rows:
        exact_target = conn.execute(
            "SELECT * FROM track_list WHERE service = %s AND song_id = %s",
            (related_service, related_song_id),
        ).fetchone()
        if exact_target and _metadata_variants(dict(exact_target)):
            anchor_rows.append(dict(exact_target))
    if not anchor_rows and related_track:
        anchor_rows.append(
            {
                "title": related_track["yt_title"],
                "artist": related_track["yt_artist"],
                "album": related_track["yt_album"],
            }
        )
    if source_uid and source_uid != related_uid:
        merge_stats = _merge_track_uids(
            conn,
            loser_uid=source_uid,
            winner_uid=related_uid,
            canonical_video=related_song_id,
            anchor_rows=anchor_rows,
        )
        status = "linked"
    else:
        merge_stats = {"merged": 0, "winner_uid": related_uid, "loser_uid": source_uid}
        status = "already_linked" if source_uid else "linked"

    conn.executemany(_UPSERT_PLATFORM_SONG_ID_SQL, [
        (related_service, related_song_id, related_uid), (service, source_song_id, related_uid),
    ])
    # A source can be its own canonical video. Write it last with the final flag.
    conn.executemany(
        """
        INSERT INTO yt_video_ids(video_id, track_uid, is_canonical)
        VALUES (%s, %s, %s)
        ON CONFLICT(video_id) DO UPDATE SET
            track_uid = excluded.track_uid, is_canonical = excluded.is_canonical
        """,
        [(source_song_id, related_uid, 0), (related_song_id, related_uid, 1)],
    )
    current = conn.execute(
        "SELECT canonical_yt_video_id FROM tracks WHERE track_uid = %s",
        (related_uid,),
    ).fetchone()
    if not current or str(current["canonical_yt_video_id"] or "") != related_song_id:
        conn.execute(
            "UPDATE tracks SET canonical_yt_video_id = %s, updated_at = %s WHERE track_uid = %s",
            (related_song_id, utc_now_iso(), related_uid),
        )
    if source_song_id != related_song_id:
        _invalidate_ytmusic_song_translation(conn, source_song_id)
    if source_metadata_changed and not (source_uid and source_uid != related_uid):
        _rebuild_track_metadata_lookup(
            conn,
            winner_uid=related_uid,
            anchor_rows=anchor_rows,
        )
    return {"status": status, **merge_stats}


def repair_source_song_relations(
    conn: Any,
    *,
    service: str = "",
    source_song_id: str = "",
    dry_run: bool = False,
) -> dict[str, int]:
    clauses: list[str] = []
    params: list[str] = []
    if service:
        clauses.append("service = %s")
        params.append(normalized_service(service))
    if source_song_id:
        clauses.append("source_song_id = %s")
        params.append(source_song_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    relations = conn.execute(
        f"SELECT * FROM source_song_relations {where} ORDER BY service, source_song_id, relation_type",
        tuple(params),
    ).fetchall()
    stats: dict[str, int] = {"scanned": len(relations)}
    for relation in relations:
        result = consolidate_source_song_relation(
            conn,
            service=relation["service"],
            source_song_id=relation["source_song_id"],
            relation_type=relation["relation_type"],
            related_service=relation["related_service"],
            related_song_id=relation["related_song_id"],
            dry_run=dry_run,
        )
        status = str(result.get("status") or "unknown")
        stats[status] = stats.get(status, 0) + 1
    return stats


def _verify_metadata_merge(
    conn: Database,
    track_uid: str,
    row: dict[str, Any],
    threshold: float = 0.5,
) -> bool:
    """기존 트랙의 소스 메타데이터와 입력 메타데이터의 유사도를 검증.

    metadata_lookup_index 키 충돌로 인한 오병합을 방지합니다.
    임계값(0.5)은 "거리에서" vs "Trip" (유사도≈0.0)은 거부하되,
    "뛰어(JUMP)" vs "뛰어" (유사도≈0.9)은 허용하는 수준입니다.
    """
    from playlists.sync import similarity

    existing_meta = conn.execute(
        """
        SELECT tl.title_ko, tl.title_en, tl.artist_ko, tl.artist_en
        FROM platform_song_ids ps
        JOIN track_list tl ON tl.service = ps.service AND tl.song_id = ps.song_id
        WHERE ps.track_uid = %s
        ORDER BY
            CASE tl.service WHEN 'melon' THEN 0 WHEN 'apple' THEN 1 ELSE 2 END
        LIMIT 1
        """,
        (track_uid,),
    ).fetchone()
    if not existing_meta:
        return True  # 메타데이터가 없으면 기존 동작 유지

    src_title = row.get("title") or row.get("title_ko") or row.get("title_en") or ""
    if not src_title:
        return True

    # 기존 트랙의 한/영 제목 모두와 비교하여 최대 유사도를 사용
    existing_titles = [
        existing_meta["title_ko"] or "",
        existing_meta["title_en"] or "",
    ]
    best_sim = max(
        (similarity(src_title, t) for t in existing_titles if t),
        default=0.0,
    )
    if best_sim < threshold:
        LOG.warning(
            "Metadata merge rejected: input='%s' vs existing='%s'/'%s' (sim=%.2f < %.2f)",
            src_title,
            existing_meta["title_ko"],
            existing_meta["title_en"],
            best_sim,
            threshold,
        )
        return False
    return True


_FAILED_STATUSES = {"failed", "duplicate_skipped", "manual_blocked"}


def _can_rebind(current_video, current_status, video_id):
    return (not current_video or current_video == video_id
            or current_status == "unmatched" or current_status in _FAILED_STATUSES)


def _existing_track_uid(song_uid, video_uid, track, video_id):
    if not track or not track["canonical_yt_video_id"]:
        return video_uid
    if video_uid and _can_rebind(track["canonical_yt_video_id"], track["match_status"], video_id):
        return video_uid
    return song_uid


def _video_metadata(row):
    return {key: row.get(key, "") for key in ("yt_title", "yt_artist", "yt_album")}


def resolve_track_uid(
    conn: Database,
    *,
    service: str,
    song_id: str,
    row: dict[str, Any],
    video_id: str | None,
) -> str:
    service = normalized_service(service)
    override = manual_override(conn, service, song_id)
    if override and str(override["action"] or "").lower() in {"block", "manual_blocked"}:
        return stable_uid(f"blocked:{service}:{song_id}")
    if override and str(override["action"] or "").lower() == "split":
        return find_track_by_service_song(conn, service, song_id) or stable_uid(f"{service}:{song_id}")
    if override and override["target_track_uid"]:
        return override["target_track_uid"]
    if override and override["canonical_yt_video_id"]:
        existing = find_track_by_video(conn, override["canonical_yt_video_id"])
        if existing:
            return existing
        return stable_uid(f"yt:{override['canonical_yt_video_id']}")

    existing_by_song = find_track_by_service_song(conn, service, song_id)
    existing_by_video = find_track_by_video(conn, video_id)
    song_track = None
    if existing_by_song:
        song_track = conn.execute(
            "SELECT canonical_yt_video_id, match_status FROM tracks WHERE track_uid = %s",
            (existing_by_song,),
        ).fetchone()
    existing = _existing_track_uid(existing_by_song, existing_by_video, song_track, video_id)
    if existing:
        return existing
    return _metadata_or_new_uid(conn, service, song_id, row, video_id)


def _metadata_or_new_uid(conn, service, song_id, row, video_id):
    fields = tuple(row.get(key) or row.get(f"{key}_en") or row.get(f"{key}_ko") or ""
                   for key in ("title", "artist", "album"))
    existing_by_meta = find_track_by_metadata(conn, *fields)
    if existing_by_meta and _verify_metadata_merge(conn, existing_by_meta, row):
        return existing_by_meta
    if video_id:
        return stable_uid(f"yt:{video_id}")
    return stable_uid(f"{service}:{song_id}" if song_id else metadata_key(*fields))


def _merged_match(service, source, match):
    # A cached match can describe a different service's release. Keep yt_album separate.
    source_only = {"album", "album_en", "album_ko", "album_id"} if service == "spotify" else ()
    return {**source, **{k: v for k, v in match.items() if v not in (None, "") and k not in source_only}}


def _observed_video(row):
    return str(row.get("video_id") or row.get("canonical_yt_video_id") or "").strip()


def _match_target(service, song_id, row, bindings):
    """Apply manual policy before automatic matching. An unbound song needs a caller-specific fallback."""
    overrides, songs, owners, tracks = bindings
    override = overrides.get(song_id) or {}
    action = str(override.get("action") or "").lower()
    video = _observed_video(row)
    status = str(row.get("status") or ("matched" if video else "failed"))
    if action in {"block", "manual_blocked"} or status == "manual_blocked":
        return stable_uid(f"blocked:{service}:{song_id}"), None, "manual_blocked", "block"
    if action == "split":
        return stable_uid(f"split:{service}:{song_id}"), video or None, status, action

    target = override.get("target_track_uid")
    chosen = override.get("canonical_yt_video_id")
    if action == "set_canonical" and chosen:
        owner = owners.get(chosen)
        if target and owner and target != owner:
            raise ValueError(f"Manual canonical video {chosen} is already owned by another track")
        return target or owner or stable_uid(f"yt:{chosen}"), chosen, "manual_override", action
    if target:
        chosen = tracks.get(target, {}).get("canonical_yt_video_id")
        return target, chosen or video, "manual_override", action
    if status in _FAILED_STATUSES or (service == "spotify" and song_id.startswith("fallback:")):
        key = song_id or metadata_key(row.get("title"), row.get("artist"), row.get("album"))
        native = service == "ytmusic" and song_id and not song_id.startswith("fallback:")
        return stable_uid(f"unmatched:{service}:{key}"), song_id if native else None, status, action

    song_uid = songs.get(song_id)
    uid = _existing_track_uid(song_uid, owners.get(video), tracks.get(song_uid), video)
    return uid, video, status, action


_SET_CANONICAL_SQL = """
    UPDATE tracks
    SET canonical_yt_video_id = %s, yt_title = %s, yt_artist = %s, yt_album = %s,
        match_status = 'manual_override', updated_at = %s
    WHERE track_uid = %s
"""


def _clear_blocked_tracks(conn, uids, now):
    conn.execute("UPDATE tracks SET canonical_yt_video_id = NULL, match_status = 'manual_blocked', "
                 "updated_at = %s WHERE track_uid = ANY(%s)", (now, uids))
    conn.execute("DELETE FROM yt_video_ids WHERE track_uid = ANY(%s)", (uids,))


def upsert_track_match(
    conn: Database,
    *,
    service: str,
    source_row: dict[str, Any],
    match_row: dict[str, Any] | None = None,
) -> str:
    service = normalized_service(service)
    merged = _merged_match(service, source_row, match_row or {})
    song_id = normalize_song_id(service, merged)
    observed = _observed_video(merged)
    bindings = _track_bindings(conn, service, [song_id], [observed] if observed else [])
    overrides, songs, owners, tracks = bindings
    uid, video, status, action = _match_target(service, song_id, merged, bindings)
    if not uid:
        uid = _metadata_or_new_uid(conn, service, song_id, merged, video)
    score = float(merged.get("score") or 0)
    if action == "block":
        ensure_track(conn, track_uid=uid, status=status, score=score)
        _clear_blocked_tracks(conn, [uid], utc_now_iso())
        conn.execute("DELETE FROM platform_song_ids WHERE service = %s AND song_id = %s", (service, song_id))
    elif action == "split":
        ensure_track(conn, track_uid=uid, video_id=video, status=status, score=score, **_video_metadata(merged))
    elif service == "spotify" and song_id.startswith("fallback:"):
        # A standalone placeholder must not bind a song or claim a manual video.
        return ensure_track(conn, track_uid=stable_uid(f"unmatched:{service}:{song_id}"), status=status, score=score)
    elif status in _FAILED_STATUSES:
        ensure_track(conn, track_uid=uid, video_id=video, status=status, score=score)
    else:
        current = tracks.get(uid) or conn.execute("SELECT * FROM tracks WHERE track_uid = %s", (uid,)).fetchone()
        old_video = current["canonical_yt_video_id"] if current else None
        forced = action == "set_canonical" and overrides[song_id].get("canonical_yt_video_id")
        conflict = old_video and video and old_video != video and not forced
        if conflict:
            record_conflict(conn, service=service, song_id=song_id, existing_track_uid=uid,
                            incoming_track_uid=owners.get(video), existing_video_id=old_video,
                            incoming_video_id=video, reason="same_track_uid_different_video", payload=merged)
        metadata = _video_metadata(merged) if video == observed else {}
        ensure_track(conn, track_uid=uid, video_id=video, status=status, score=score, **metadata)
        if forced and old_video != video:
            _, title, artist, album, _ = _canonical_track_values(current, video_id=video, allow_switch=True, **metadata)
            conn.execute(_SET_CANONICAL_SQL, (video, title, artist, album, utc_now_iso(), uid))
            _sync_canonical_video_flags(conn, [uid])
        bound_uid = songs.get(song_id)
        bound = tracks.get(bound_uid)
        if (bound and bound_uid != uid and action != "set_canonical"
                and not _can_rebind(bound["canonical_yt_video_id"], bound["match_status"], old_video if conflict else video)):
            record_conflict(conn, service=service, song_id=song_id, existing_track_uid=bound_uid,
                            incoming_track_uid=uid, existing_video_id=bound["canonical_yt_video_id"],
                            incoming_video_id=video, reason="service_song_id_already_bound", payload=merged)
            uid = bound_uid
        upsert_metadata_lookup(conn, track_uid=uid, row=source_row if conflict else merged, source=status, score=score)

    if song_id:
        bind = action == "split" or status not in _FAILED_STATUSES or bool(video)
        upsert_track_list_metadata(conn, service=service, song_id=song_id, track_uid=uid, row=merged, bind_source_id=bind)
    return uid


def start_match_run(
    conn: Database,
    *,
    service: str,
    job_name: str = "",
    source_variant: str = "default",
    reference_period: str = "",
    started_at: str,
    source: str = "",
    total_tracks: int = 0,
) -> str:
    service = normalized_service(service)
    job_name = require_job_name(job_name)
    source_variant = normalize_source_variant(source_variant)
    run_id = hashlib.sha1(
        f"{service}|{job_name}|{source_variant}|{reference_period}|{started_at}".encode("utf-8")
    ).hexdigest()
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO match_runs(
            run_id, service, job_name, source_variant, reference_period, started_at,
            source, status, completed_at, total_tracks, created_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'running', NULL, %s, %s)
        ON CONFLICT(run_id) DO UPDATE SET
            job_name = excluded.job_name,
            source_variant = excluded.source_variant,
            reference_period = excluded.reference_period,
            total_tracks = excluded.total_tracks,
            source = excluded.source,
            status = 'running',
            completed_at = NULL
        """,
        (run_id, service, job_name, source_variant, reference_period, started_at, source, total_tracks, now),
    )
    return run_id


_UPSERT_MATCH_ATTEMPT_SQL = """
INSERT INTO match_attempts(
    run_id, service, song_id, track_uid, rank_order,
    video_id, score, title_score, artist_score,
    album_score, yt_result_type, query, status, match_method, origin_method,
    created_at
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (run_id, service, song_id, rank_order) DO UPDATE SET
    track_uid = EXCLUDED.track_uid,
    rank_order = EXCLUDED.rank_order,
    video_id = EXCLUDED.video_id,
    score = EXCLUDED.score,
    title_score = EXCLUDED.title_score,
    artist_score = EXCLUDED.artist_score,
    album_score = EXCLUDED.album_score,
    yt_result_type = EXCLUDED.yt_result_type,
    query = EXCLUDED.query,
    status = EXCLUDED.status,
    match_method = EXCLUDED.match_method,
    origin_method = EXCLUDED.origin_method,
    created_at = EXCLUDED.created_at
"""


def _match_scores(row):
    return tuple(float(row.get(key) or 0) for key in ("score", "title_score", "artist_score", "album_score"))


def _attempt_params(run_id, service, song_id, track_uid, rank, row, now):
    status, query = row.get("status", ""), row.get("query", "")
    method, origin, _ = match_method_for_status(status, query)
    return (
        run_id, service, song_id, track_uid, rank, row.get("video_id", ""), *_match_scores(row),
        row.get("yt_result_type", ""), query, status,
        row.get("match_method", method), row.get("origin_method", origin), now,
    )


def record_match_attempt(
    conn: Database,
    *,
    run_id: str,
    service: str,
    song_id: str,
    track_uid: str,
    row: dict[str, Any],
) -> None:
    params = _attempt_params(run_id, normalized_service(service), song_id, track_uid,
                             int(row.get("rank") or 0), row, utc_now_iso())
    conn.execute(_UPSERT_MATCH_ATTEMPT_SQL, params)


_UPSERT_MATCH_CANDIDATE_SQL = """
INSERT INTO match_candidates(
    run_id, service, song_id, rank_order, candidate_order, video_id,
    yt_title, yt_artist, yt_album, score, title_score, artist_score,
    album_score, yt_result_type, query, created_at
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (run_id, service, song_id, rank_order, candidate_order) DO UPDATE SET
    video_id = EXCLUDED.video_id,
    yt_title = EXCLUDED.yt_title,
    yt_artist = EXCLUDED.yt_artist,
    yt_album = EXCLUDED.yt_album,
    score = EXCLUDED.score,
    title_score = EXCLUDED.title_score,
    artist_score = EXCLUDED.artist_score,
    album_score = EXCLUDED.album_score,
    yt_result_type = EXCLUDED.yt_result_type,
    query = EXCLUDED.query,
    created_at = EXCLUDED.created_at
"""


def _candidate_params(run_id, service, song_id, rank, candidates, now):
    for index, row in enumerate(candidates, 1):
        yield (
            run_id, service, song_id, rank, index,
            row.get("video_id") or row.get("videoId", ""),
            row.get("yt_title") or row.get("title", ""),
            row.get("yt_artist") or row.get("artist", ""),
            row.get("yt_album") or row.get("album", ""),
            *_match_scores(row), row.get("yt_result_type") or row.get("resultType", ""),
            row.get("query", ""), now,
        )


def record_match_candidates(
    conn: Database,
    *,
    run_id: str,
    service: str,
    song_id: str,
    rank_order: int,
    candidates: Iterable[dict[str, Any]],
) -> None:
    for params in _candidate_params(run_id, normalized_service(service), song_id,
                                    int(rank_order or 0), candidates, utc_now_iso()):
        conn.execute(_UPSERT_MATCH_CANDIDATE_SQL, params)


def cleanup_old_attempts_and_candidates(conn: Database, days: int = 15) -> None:
    """15일이 지난 매칭 시도 이력 및 검색 후보 데이터를 삭제하여 용량을 최적화합니다."""
    for table in ("match_attempts", "match_candidates"):
        conn.execute(f"DELETE FROM {table} WHERE created_at::timestamptz < now() - make_interval(days => %s)",
                     (int(days),))


def get_expected_track_count(job_name: str) -> int | None:
    job = str(job_name).lower().strip()
    if "top-songs" in job:
        return 200
    if "top-100" in job or "hot-100" in job or "gen-z" in job:
        return 100
    if "top-25" in job:
        return 25
    return None


def _validate_track_count(job_name: str, actual: int) -> bool:
    """Return whether this is a full chart with an expected rank range."""
    expected = get_expected_track_count(job_name)
    if expected is None:
        return False

    is_dynamic_apple_chart = job_name.lower().strip() == "kr-top-songs"
    valid = (
        0.95 * expected <= actual <= expected
        if is_dynamic_apple_chart
        else actual == expected
    )
    if valid:
        return True

    expectation = f"95%-100% of {expected}" if is_dynamic_apple_chart else f"exactly {expected}"
    if os.environ.get("BYPASS_TRACK_COUNT_VAL") == "true":
        LOG.warning(
            "Track count validation bypassed. Job '%s' has %d tracks, expected %s.",
            job_name,
            actual,
            expectation,
        )
        return False

    raise ValueError(
        f"Validation Error: Job '{job_name}' has {actual} tracks, "
        f"but expected {expectation} tracks. Aborting database persistence to prevent corruption. "
        f"Set BYPASS_TRACK_COUNT_VAL=true to bypass."
    )


def _validated_rank(row: dict[str, Any], *, label: str) -> int:
    # Accept integer text without truncating fractions or treating True as rank 1.
    try:
        rank = int(str(row.get("rank") or 0))
    except ValueError as exc:
        raise ValueError(f"{label} has an invalid rank: {row.get('rank')!r}") from exc
    if rank <= 0:
        raise ValueError(f"{label} must have a positive rank, found {rank}")
    return rank


def _validate_raw_tracks(service: str, job_name: str, rows: list[dict[str, Any]]):
    full_chart = _validate_track_count(job_name, len(rows))
    if not rows:
        raise ValueError(f"Raw chart '{job_name}' is empty; refusing full replacement.")
    ranks: set[int] = set()
    for index, row in enumerate(rows, 1):
        song_id = normalize_song_id(service, row)
        if not song_id:
            raise ValueError(f"Raw chart '{job_name}' row {index} has no source song_id.")
        rank = _validated_rank(row, label=f"Raw chart '{job_name}' row {index}")
        if rank in ranks:
            raise ValueError(f"Raw chart '{job_name}' contains duplicate rank slot {rank}.")
        ranks.add(rank)
        row.update(song_id=song_id, rank=rank)
    if full_chart and max(ranks) != len(rows):
        raise ValueError(f"Raw chart '{job_name}' requires ranks 1 through {len(rows)}.")
    return rows


def _validate_effective_tracks(
    service: str,
    job_name: str,
    tracks: list[dict[str, Any]],
    matches: list[dict[str, Any]],
):
    if not tracks:
        raise ValueError(f"Effective chart '{job_name}' is empty.")
    if len(tracks) != len(matches):
        raise ValueError(
            f"Effective chart '{job_name}' has {len(tracks)} tracks but {len(matches)} match results."
        )
    track_keys: set[tuple[str, int]] = set()
    track_by_song = {}
    ranks: set[int] = set()
    for index, row in enumerate(tracks, 1):
        song_id = normalize_song_id(service, row)
        if not song_id:
            raise ValueError(f"Effective chart '{job_name}' row {index} has no source song_id.")
        rank = _validated_rank(row, label=f"Effective chart '{job_name}' row {index}")
        if song_id in track_by_song:
            raise ValueError(f"Effective chart '{job_name}' contains duplicate song_id {song_id!r}.")
        if rank in ranks:
            raise ValueError(f"Effective chart '{job_name}' contains duplicate rank slot {rank}.")
        track_by_song[song_id] = row
        ranks.add(rank)
        track_keys.add((song_id, rank))
    matches_by_key = {
        (normalize_song_id(service, row), _validated_rank(row, label=f"Match result for '{job_name}'")): row
        for row in matches
    }
    if track_keys != matches_by_key.keys():
        raise ValueError(f"Effective tracks and match results differ for chart '{job_name}'.")
    return track_by_song, matches_by_key


def data_snapshot_ready(conn, *, service: str, job_name: str, started_at: str,
                        source_variant: str = "default") -> bool:
    """Check the requested execution, even when a previous run is still active."""
    run = conn.execute(
        """SELECT * FROM match_runs WHERE service = %s AND job_name = %s
           AND source_variant = %s AND started_at = %s
           ORDER BY created_at DESC LIMIT 1""",
        (normalized_service(service), job_name, source_variant, started_at),
    ).fetchone()
    return _snapshot_ready(conn, run)


def _snapshot_ready(conn, run):
    if not run or run["status"] != "completed" or not run["completed_at"]:
        return False
    service, job_name = run["service"], run["job_name"]
    raw = [dict(row) for row in conn.execute(
        """SELECT song_id, rank_order AS rank FROM playlist_order
           WHERE service = %s AND job_name = %s AND source_variant = %s
             AND reference_period = %s ORDER BY rank_order""",
        (service, job_name, run["source_variant"], run["reference_period"]),
    ).fetchall()]
    try:
        _validate_raw_tracks(service, job_name, raw)
    except ValueError:
        return False
    effective = {}
    for row in raw:
        effective.setdefault(row["song_id"], row["rank"])
    attempts = conn.execute(
        """SELECT song_id, rank_order, status, video_id FROM match_attempts
           WHERE run_id = %s AND service = %s""", (run["run_id"], service),
    ).fetchall()
    final_statuses = MATCHED_STATUSES | _FAILED_STATUSES
    if len(attempts) != len(effective) or any(a["status"] not in final_statuses for a in attempts):
        return False
    if {(a["song_id"], a["rank_order"]) for a in attempts} != set(effective.items()):
        return False
    matched = sum(bool(a["video_id"]) and a["status"] in MATCHED_STATUSES for a in attempts)
    return (run["total_tracks"] == len(effective)
            and run["matched_tracks"] == matched
            and run["failed_tracks"] == len(effective) - matched)


@contextmanager
def _crawl_connection(conn, commit=True):
    if conn is None:
        with connect() as new_conn:
            yield new_conn
        return
    if conn.connection.autocommit:
        raise ValueError("Chart updates require a transaction.")
    try:
        yield conn
        if commit:
            conn.commit()
    except BaseException:
        if commit:
            conn.rollback()
        raise


def _lock_chart(conn, service, job_name, source_variant, chart_date, period, kind):
    resolved_period = reference_period_for_date(job_name, chart_date, period)
    if not resolved_period:
        raise ValueError(f"Could not resolve reference period for {kind} '{job_name}'.")
    scope = (normalized_service(service), job_name, source_variant, resolved_period)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("|".join(scope),))
    return scope


def _persist_crawled_tracks_impl(conn, scope, slots):
    service = scope[0]
    conn.execute(
        """
        UPDATE match_runs
        SET status = 'stale', completed_at = NULL
        WHERE service = %s AND job_name = %s AND source_variant = %s
          AND reference_period = %s AND status = 'completed'
        """,
        scope,
    )
    LOG.info("Cleaning up existing playlist_order records for %s / %s / %s (period: %s)", *scope)
    conn.execute(
        """
        DELETE FROM playlist_order
        WHERE service = %s AND job_name = %s AND source_variant = %s AND reference_period = %s
        """,
        scope,
    )

    owners = _song_owners(conn, service, (row["song_id"] for row in slots))
    now = utc_now_iso()
    tracks = []
    bindings = []
    metadata = []
    order = []
    for row in slots:
        song_id, rank = row["song_id"], row["rank"]
        if song_id not in owners:
            owners[song_id] = stable_uid(f"unmatched:{service}:{song_id}")
        uid = owners[song_id]
        tracks.append((uid, None, "", "", "", "unmatched", 0.0, now, now))
        bindings.append((service, song_id, uid))
        metadata.append(track_list_metadata_params(service=service, song_id=song_id, row=row))
        order.append((*scope, song_id, rank))

    conn.executemany(
        """
        INSERT INTO tracks (
            track_uid, canonical_yt_video_id, yt_title, yt_artist, yt_album,
            match_status, best_score, created_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT(track_uid) DO UPDATE SET
            canonical_yt_video_id = COALESCE(tracks.canonical_yt_video_id, excluded.canonical_yt_video_id),
            updated_at = excluded.updated_at
        """,
        tracks,
    )
    conn.executemany(_UPSERT_PLATFORM_SONG_ID_SQL, bindings)
    # Chart and DJ rows share the same Melon song ID. Keep chart metadata authoritative.
    if service == "melon" and scope[1] in melon_dj_jobs():
        conn.executemany(_INSERT_TRACK_LIST_SQL + " ON CONFLICT(service, song_id) DO NOTHING", metadata)
    else:
        conn.executemany(_UPSERT_TRACK_LIST_SQL, metadata)
    conn.executemany(
        """
        INSERT INTO playlist_order(service, job_name, source_variant, reference_period, song_id, rank_order)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        order,
    )


def prepare_charts(service, job_name, tracks, *, source_variant="default", source_charts=None):
    """Validate the original slots before matching, including repeated songs at different ranks."""
    return {
        variant: _validate_raw_tracks(service, job_name, [row_dict(track) for track in rows])
        for variant, rows in {**(source_charts or {}), normalize_source_variant(source_variant): tracks}.items()
    }


def _replace_charts(conn, scope, charts):
    service, job, main, period = scope
    # Source metadata is applied before the merged chart and its manual overrides.
    for variant in sorted(charts.keys() - {main}):
        source = _lock_chart(conn, service, job, variant, period, period, "source chart")
        _persist_crawled_tracks_impl(conn, source, charts[variant])
    _persist_crawled_tracks_impl(conn, scope, charts[main])


def persist_crawled_tracks(
    *,
    service: str,
    job_name: str = "",
    source_variant: str = "default",
    chart_date: str,
    reference_period: str | None = None,
    chart_period: str | None = None,
    tracks: Iterable[Any],
    conn: Any = None,
    commit: bool = True,
    source_charts: dict | None = None,
) -> None:
    """Replace the chart directly for an explicit raw-only import."""
    job_name = require_job_name(job_name)
    source_variant = normalize_source_variant(source_variant)
    charts = prepare_charts(service, job_name, tracks, source_variant=source_variant, source_charts=source_charts)
    with _crawl_connection(conn, commit) as db:
        scope = _lock_chart(db, service, job_name, source_variant, chart_date,
                            reference_period or chart_period, "raw chart")
        _replace_charts(db, scope, charts)


def _check_chart_start(conn, scope, started_at):
    previous = conn.execute("""
        SELECT started_at FROM match_runs
        WHERE service=%s AND job_name=%s AND source_variant=%s AND reference_period=%s AND status='completed'
    """, scope)
    if any(datetime.fromisoformat(row[0]) >= datetime.fromisoformat(started_at) for row in previous):
        raise ValueError("A newer or equal chart run has already completed.")


def _save_match_attempts(conn, run_id, service, attempts, canonical, now):
    """Keep observed IDs as evidence. Select playlist IDs only after every binding is final."""
    videos = {}
    held_ranks = []
    params = []
    for rank, song_id, uid, attempt in sorted(attempts):
        video = None
        if attempt["status"] in MATCHED_STATUSES:
            video = canonical.get(uid)
            if not video and service == "spotify" and song_id.startswith("fallback:"):
                # Temporary Spotify IDs can be searched but have no permanent video binding.
                video = attempt["video_id"]

        # Playability evidence only covers the exact replacement checked by Weekly.
        hold = attempt.get("hold_reason")
        if hold and video and video != attempt["verified_video_id"]:
            attempt["query"] = hold
        if hold and attempt["query"] == hold:
            held_ranks.append(rank)
        elif video and video in videos:
            LOG.warning("playlist_duplicate_suppressed: %s:%s -> %s", service, song_id, video)
            if service == "ytmusic" and not hold:
                attempt["query"] = (attempt["query"] + ";playlist_duplicate_suppressed").strip(";")
        elif video:
            videos[video] = None
        params.append(_attempt_params(run_id, service, song_id, uid, rank, attempt, now))
    conn.executemany(_UPSERT_MATCH_ATTEMPT_SQL, params)
    return list(videos), held_ranks


def _persist_crawl_run_bulk_impl(conn, scope, started_at, track_by_song, matches_by_key):
    service, job_name, source_variant, resolved_period = scope
    is_dj = service == "melon" and job_name in melon_dj_jobs()
    run_id = start_match_run(conn, service=service, job_name=job_name, source_variant=source_variant,
                             reference_period=resolved_period, started_at=started_at, source="crawler",
                             total_tracks=len(track_by_song))
    videos = [_observed_video(match) for match in matches_by_key.values()]
    bindings = _track_bindings(conn, service, track_by_song, filter(None, videos))
    overrides, _, video_to_uid, tracks_by_uid = bindings

    # Another song can match the newly chosen video before the manual row is processed.
    manual_targets = {}
    for (song_id, _), match in matches_by_key.items():
        override = overrides.get(song_id)
        if not override or override["action"].lower() != "set_canonical" or match.get("status") == "manual_blocked":
            continue
        uid, video = override["target_track_uid"], override["canonical_yt_video_id"]
        if uid and video:
            if manual_targets.setdefault(uid, video) != video:
                raise ValueError(f"Multiple manual canonical videos for track {uid}")
            video_to_uid.setdefault(video, uid)

    now = utc_now_iso()
    tracks_params: list[tuple[Any, ...]] = []
    platform_song_ids_params: list[tuple[Any, ...]] = []
    track_list_params: list[tuple[Any, ...]] = []
    attempts = []
    match_candidate_params: list[tuple[Any, ...]] = []
    metadata_params: list[tuple[Any, ...]] = []
    blocked_song_ids: list[str] = []
    blocked_track_uids: list[str] = []
    manual_canonical_updates = []
    matched_count = 0
    cache_hits = 0
    proxy_hits = 0

    for (song_id, rank_order), match in matches_by_key.items():
        source_row = track_by_song[song_id]
        merged = _merged_match(service, source_row, match)
        observed_video_id = _observed_video(merged)
        score = float(merged.get("score") or 0)
        track_uid, canonical_video, status, override_action = _match_target(service, song_id, merged, bindings)
        if not track_uid:
            track_uid = stable_uid(f"yt:{canonical_video}" if canonical_video else f"{service}:{song_id}")
        if override_action == "block":
            blocked_song_ids.append(song_id)
            blocked_track_uids.append(track_uid)

        current_track = tracks_by_uid.get(track_uid) or {}
        metadata = _video_metadata(merged) if not observed_video_id or observed_video_id == canonical_video else {}
        if is_dj and current_track.get("canonical_yt_video_id") == canonical_video:
            metadata = {key: value for key, value in metadata.items() if not current_track.get(key)}
        allow_switch = (override_action in {"set_canonical", "split"}
                        or (track_uid in manual_targets and manual_targets[track_uid] == canonical_video))
        canonical_video, canonical_title, canonical_artist, canonical_album, identity_supported = _canonical_track_values(
            current_track, video_id=canonical_video, allow_switch=allow_switch, **metadata,
        )
        identity_conflict = bool(observed_video_id and not identity_supported)
        if identity_conflict:
            record_conflict(conn, service=service, song_id=song_id, existing_track_uid=track_uid,
                            incoming_track_uid=video_to_uid.get(observed_video_id),
                            existing_video_id=current_track.get("canonical_yt_video_id"),
                            incoming_video_id=observed_video_id, reason="same_track_uid_different_video", payload=merged)
            persisted_status = str(current_track.get("match_status") or status)
            persisted_score = float(current_track.get("best_score") or 0)
        else:
            persisted_status, persisted_score = status, score
        tracks_by_uid[track_uid] = dict(current_track, track_uid=track_uid, canonical_yt_video_id=canonical_video,
                                        yt_title=canonical_title, yt_artist=canonical_artist, yt_album=canonical_album,
                                        match_status=persisted_status, best_score=persisted_score)
        tracks_params.append((track_uid, canonical_video, canonical_title, canonical_artist, canonical_album,
                              persisted_status, persisted_score, now, now))
        if override_action == "set_canonical" and canonical_video:
            manual_canonical_updates.append((canonical_video, canonical_title, canonical_artist, canonical_album,
                                             now, track_uid))
        accepted = status in MATCHED_STATUSES
        if not (service == "spotify" and song_id.startswith("fallback:")):
            if override_action == "split" or (canonical_video and accepted):
                platform_song_ids_params.append((service, song_id, track_uid))
            if not is_dj:
                track_list_params.append(track_list_metadata_params(service=service, song_id=song_id, row=merged))
        if canonical_video and accepted and override_action != "split":
            metadata_params.extend(metadata_lookup_params(track_uid=track_uid, source=status, score=score,
                                                          row=source_row if identity_conflict else merged))
        attempt = dict(match, video_id=observed_video_id or canonical_video or "",
                       query=merged.get("query", ""), status=status)
        attempts.append((rank_order, song_id, track_uid, attempt))
        match_candidate_params.extend(_candidate_params(
            run_id, service, song_id, rank_order, match.get("candidates") or (), now,
        ))
        if accepted and attempt["video_id"]:
            matched_count += 1
        if match.get("status") == "cached_match" or match.get("query") == "db_cache":
            cache_hits += 1
        if match.get("status") == "proxy_matched":
            proxy_hits += 1

    conn.executemany(_UPSERT_TRACK_SQL, tracks_params)
    if blocked_track_uids:
        _clear_blocked_tracks(conn, blocked_track_uids, now)
    if manual_canonical_updates:
        conn.executemany(_SET_CANONICAL_SQL, manual_canonical_updates)
    canonical = _sync_canonical_video_flags(conn, [params[0] for params in tracks_params])
    if platform_song_ids_params:
        conn.executemany(_UPSERT_PLATFORM_SONG_ID_SQL, platform_song_ids_params)
    if blocked_song_ids:
        conn.execute("DELETE FROM platform_song_ids WHERE service = %s AND song_id = ANY(%s)",
                     (service, blocked_song_ids))
    if track_list_params:
        conn.executemany(_UPSERT_TRACK_LIST_SQL, track_list_params)
    if metadata_params:
        conn.executemany(_UPSERT_METADATA_SQL, metadata_params)
    publication = _save_match_attempts(conn, run_id, service, attempts, canonical, now)
    if match_candidate_params:
        conn.executemany(_UPSERT_MATCH_CANDIDATE_SQL, match_candidate_params)
    cleanup_old_attempts_and_candidates(conn, days=15)
    run = conn.execute(
        """
        UPDATE match_runs
        SET matched_tracks = %s, failed_tracks = %s, cache_hits = %s, proxy_hits = %s,
            status = 'completed', completed_at = %s
        WHERE run_id = %s RETURNING *
        """,
        (matched_count, len(track_by_song) - matched_count, cache_hits, proxy_hits, utc_now_iso(), run_id),
    ).fetchone()
    if not _snapshot_ready(conn, run):
        raise ValueError(f"Matches are incomplete or differ from the raw snapshot for {job_name}.")
    return publication


def persist_crawl_run(
    *,
    service: str,
    job_name: str = "",
    source_variant: str = "default",
    chart_date: str,
    reference_period: str | None = None,
    chart_period: str | None = None,
    started_at: str,
    tracks: Iterable[Any],
    matches: Iterable[Any],
    conn: Any = None,
    skip_playlist_order: bool = False,
    charts: dict | None = None,
) -> tuple[list[str], list[int]]:
    """Commit ranks and matches, then return ordered unique videos and held source ranks."""
    job_name = require_job_name(job_name)
    source_variant = normalize_source_variant(source_variant)
    track_rows = [row_dict(t) for t in tracks]
    match_rows = [row_dict(m) for m in matches]
    track_by_song, matches_by_key = _validate_effective_tracks(service, job_name, track_rows, match_rows)
    with _crawl_connection(conn) as db:
        scope = _lock_chart(db, service, job_name, source_variant, chart_date,
                            reference_period or chart_period, "match run")
        _check_chart_start(db, scope, started_at)
        if not skip_playlist_order:
            if not charts or source_variant not in charts:
                raise ValueError("Missing raw chart for this matching run.")
            _replace_charts(db, scope, charts)
        return _persist_crawl_run_bulk_impl(db, scope, started_at, track_by_song, matches_by_key)


def _normalize_playlist_items(items, *, require_set_video_id, require_contiguous=True):
    normalized, seen = [], set()
    for index, item in enumerate(items, 1):
        if isinstance(item, str):
            video_id, slot, position = item.strip(), "", index
        elif isinstance(item, Mapping):
            video_id = str(item.get("videoId") or item.get("video_id") or item.get("requestedVideoId") or "").strip()
            slot = str(item.get("setVideoId") or item.get("set_video_id") or "").strip()
            try:
                position = int(item.get("position") or index)
            except (TypeError, ValueError) as exc:
                raise ValueError("Playlist item position must be an integer") from exc
        else:
            raise ValueError("Playlist evidence items must be strings or mappings")
        if not video_id or position < 1:
            raise ValueError("Playlist evidence items need a video ID and positive position")
        if require_set_video_id and not slot:
            raise ValueError(f"Playlist item {position} is missing setVideoId")
        if slot:
            if slot in seen:
                raise ValueError(f"Duplicate setVideoId in playlist evidence: {slot}")
            seen.add(slot)
        normalized.append({"position": position, "video_id": video_id, "set_video_id": slot})
    if require_contiguous and any(item["position"] != i for i, item in enumerate(normalized, 1)):
        raise ValueError("Playlist snapshot positions must be contiguous and ordered")
    return normalized


def _playlist_ids(values):
    return [str(value).strip() for value in values if value and str(value).strip()]


def _playlist_snapshot(items, video_ids, *, require_slots, mismatch):
    ids = _playlist_ids(video_ids)
    if items is None:
        return _normalize_playlist_items(ids, require_set_video_id=False)
    rows = _normalize_playlist_items(items, require_set_video_id=require_slots)
    if ids and ids != [item["video_id"] for item in rows]:
        raise ValueError(mismatch)
    return rows


def _decode_recovery_payload(value: Any) -> dict[str, Any]:
    try:
        payload = json.loads(value or "{}") if not isinstance(value, dict) else dict(value)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _playlist_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _playlist_differences(run):
    try:
        return json.loads(run.get("differences_json") or "[]")
    except (TypeError, ValueError):
        return []


def _playlist_update_state_fingerprint(run: Mapping[str, Any]) -> str:
    value = _playlist_json([
        run.get("update_run_id"), run.get("playlist_id"), run.get("status"), run.get("completed_at"),
        run.get("error") or "", run.get("differences_json") or "[]", int(run.get("evidence_version") or 0),
        run.get("recovery_payload_json") or "{}",
    ])
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _next_evidence_seq(payload: Mapping[str, Any]) -> int:
    values = [
        int(entry.get("seq") or 0)
        for name in ("events", "outcomes")
        for entry in payload.get(name, [])
        if isinstance(entry, Mapping)
    ]
    return max([int(payload.get("next_seq") or 1) - 1, *values], default=0) + 1


def _locked_playlist_update_run(conn, update_run_id, expected, fingerprint, action):
    row = conn.execute(
        "SELECT * FROM playlist_update_runs WHERE update_run_id = %s FOR UPDATE", (update_run_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"Unknown playlist update run: {update_run_id}")
    run = dict(row)
    if run["status"] not in expected:
        raise RuntimeError(f"Playlist update status changed: expected {sorted(expected)}, found {run['status']}")
    if fingerprint and fingerprint != _playlist_update_state_fingerprint(run):
        raise RuntimeError(f"Playlist update evidence changed before {action}")
    payload = _decode_recovery_payload(run["recovery_payload_json"])
    return run, payload, _playlist_payload_is_complete(run, payload)


def _save_playlist_evidence(conn, run, payload):
    body = _playlist_json(payload)
    # Check the stored intent without sending the growing history back on every edit.
    saved = conn.execute(
        """UPDATE playlist_update_runs AS r SET recovery_payload_json = expected.body
           FROM (VALUES (%s, %s)) AS expected(body, status)
           WHERE r.update_run_id = %s AND r.status = expected.status
           RETURNING r.recovery_payload_json = expected.body AND r.status = expected.status AS saved""",
        (body, run["status"], run["update_run_id"]),
    ).fetchone()
    if not saved or not saved["saved"]:
        raise RuntimeError("Playlist update evidence was not saved")
    run["recovery_payload_json"] = body
    return _playlist_update_state_fingerprint(run)


def _require_playlist_claim(payload: Mapping[str, Any], claim_token: str) -> None:
    expected = str((payload.get("claim") or {}).get("token") or "")
    if not expected or not claim_token or claim_token != expected:
        raise RuntimeError("Playlist update claim token is missing or stale")


def _playlist_payload_is_complete(run: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    if int(run.get("evidence_version") or 0) != 1 or int(payload.get("version") or 0) != 1:
        return False
    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, Mapping) or snapshot.get("complete") is not True:
        return False
    requested = snapshot.get("requested_video_ids")
    existing = snapshot.get("existing_items")
    if not isinstance(requested, list) or not isinstance(existing, list):
        return False
    if len(requested) != int(run.get("requested_count") or 0):
        return False
    if len(existing) != int(run.get("existing_count") or 0):
        return False
    if not all(isinstance(video, str) and video for video in requested):
        return False
    slots = set()
    for position, item in enumerate(existing, 1):
        if (not isinstance(item, Mapping) or item.get("position") != position
                or not item.get("video_id") or not item.get("set_video_id")):
            return False
        slots.add(str(item["set_video_id"]))
    claim = payload.get("claim")
    return len(slots) == len(existing) and isinstance(claim, Mapping) and bool(claim.get("token"))


def _append_payload_entry(payload, collection, entry, now):
    stored = dict(entry, seq=_next_evidence_seq(payload), at=now)
    payload.setdefault(collection, []).append(stored)
    payload["next_seq"] = stored["seq"] + 1
    return stored


def _move_plan(event):
    if event["operation"] == "move":
        return [{"set_video_id": event["items"][0]["set_video_id"],
                 "successor_set_video_id": event["successor_set_video_id"]}]
    return event["moves"]


def _playlist_items_after_moves(intent):
    before = {row["set_video_id"]: row for row in intent["before_items"]}
    slots = list(before)
    for move in _move_plan(intent):
        _move_playlist_slot(slots, move["set_video_id"], move["successor_set_video_id"])
    return [before[slot] for slot in slots]


def _normalize_playlist_evidence_event(event: Mapping[str, Any]) -> dict[str, Any]:
    phase = str(event.get("phase") or "")
    operation = str(event.get("operation") or "")
    state = str(event.get("state") or "")
    if phase not in PLAYLIST_EVIDENCE_PHASES:
        raise ValueError(f"Unsupported playlist evidence phase: {phase}")
    if operation not in PLAYLIST_EVIDENCE_OPERATIONS:
        raise ValueError(f"Unsupported playlist evidence operation: {operation}")
    if state not in PLAYLIST_EVIDENCE_STATES:
        raise ValueError(f"Unsupported playlist evidence state: {state}")
    try:
        chunk_order = int(event.get("chunk_order") or 0)
        attempt = int(event.get("attempt") or 1)
        intent_seq = int(event.get("intent_seq") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("Playlist evidence sequence fields must be integers") from exc
    if chunk_order < 0 or attempt < 1:
        raise ValueError("Playlist evidence chunk and attempt must be non-negative")
    items = _normalize_playlist_items(
        event.get("items") or (),
        require_set_video_id=(operation == "remove" and state == "intent")
        or (operation == "add" and state == "ack")
        or operation in {"move", "move_batch"}
        or (
            operation == "observe"
            and state == "verified"
            and event.get("observation_complete") is True
        ),
        require_contiguous=False,
    )
    normalized: dict[str, Any] = {
        "phase": phase,
        "operation": operation,
        "state": state,
        "chunk_order": chunk_order,
        "attempt": attempt,
        "items": items,
    }
    if operation == "move":
        successor = event.get("successor_set_video_id")
        if state not in {"intent", "ack", "ambiguous"} or len(items) != 1 or not isinstance(successor, str) or successor == items[0]["set_video_id"]:
            raise ValueError("Move evidence needs one owned item and a distinct successor")
        normalized["successor_set_video_id"] = successor
    if operation == "move_batch":
        moves = event.get("moves")
        slots = [item["set_video_id"] for item in items]
        if (state not in {"intent", "ack", "ambiguous"} or not 1 <= len(items) <= 50
                or len(set(slots)) != len(slots) or not isinstance(moves, list) or len(moves) != len(items)
                or any(not isinstance(move, Mapping) or move.get("set_video_id") != slot
                       or not isinstance(move.get("successor_set_video_id"), str)
                       or move["successor_set_video_id"] == slot for move, slot in zip(moves, slots))):
            raise ValueError("Move batch evidence needs 1–50 distinct owned items and their exact ordered plan")
        normalized["moves"] = [{"set_video_id": move["set_video_id"],
                                "successor_set_video_id": move["successor_set_video_id"]} for move in moves]
    for key in ("before_items", "after_items"):
        if key in event:
            normalized[key] = _normalize_playlist_items(
                event.get(key) or (),
                require_set_video_id=True,
                require_contiguous=True,
            )
    if operation in {"move", "move_batch"} and state == "intent":
        if not normalized.get("before_items"):
            raise ValueError("Move intent needs a complete before snapshot")
        by_slot = {item["set_video_id"]: item["video_id"] for item in _playlist_items_after_moves(normalized)}
        if any(by_slot[item["set_video_id"]] != item["video_id"] for item in items):
            raise ValueError("Move items do not match their before snapshot")
    if state in {"ack", "ambiguous"}:
        if intent_seq < 1:
            raise ValueError("Playlist evidence receipt needs intent_seq")
        normalized["intent_seq"] = intent_seq
    for key in ("provider_status", "error", "attestation", "reconciliation_action"):
        if event.get(key):
            normalized[key] = str(event[key])
    for key in ("observation_complete", "verification_matches", "restore_verified", "identity_review_required"):
        if key in event:
            normalized[key] = bool(event[key])
    for key in ("review_checks", "differences"):
        if key in event:
            if not isinstance(event[key], list):
                raise ValueError(f"Playlist evidence {key} must be a list")
            normalized[key] = json.loads(json.dumps(event[key], ensure_ascii=False, default=str))
    if "publication_mode" in event:
        if event["publication_mode"] != "partial" or phase not in {"publish", "reconcile"} or (
            operation, state
        ) != ("observe", "verified"):
            raise ValueError("Partial publication policy requires a publish/reconcile observation")
        effective = event.get("effective_video_ids")
        excluded = event.get("excluded_items")
        if not isinstance(effective, list) or not effective or any(
            not isinstance(video_id, str) or not video_id.strip() for video_id in effective
        ):
            raise ValueError("Partial publication needs a non-empty effective video list")
        if not isinstance(excluded, list) or not excluded:
            raise ValueError("Partial publication needs explicit excluded items")
        exclusions = []
        for item in excluded:
            if not isinstance(item, Mapping) or type(item.get("position")) is not int or item["position"] < 1:
                raise ValueError("Excluded playlist positions must be positive integers")
            hidden = item.get("reason") == "confirmed_deleted_hidden"
            keys = ("requested_video_id", "reason") if hidden else ("requested_video_id", "actual_video_id", "reason")
            if (hidden and ("actual_video_id" not in item or item["actual_video_id"] is not None)) or any(
                not isinstance(item.get(key), str) or not item[key].strip()
                for key in keys
            ):
                raise ValueError("Excluded playlist items need requested/actual IDs and a reason")
            exclusions.append({
                "position": item["position"],
                **{key: item[key] for key in ("requested_video_id", "actual_video_id", "reason")},
            })
        normalized.update(
            publication_mode="partial",
            effective_video_ids=list(effective),
            excluded_items=exclusions,
        )
    return normalized


def _latest_partial_publication(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    return next(
        (
            event for event in reversed(payload.get("events", []))
            if isinstance(event, Mapping) and event.get("publication_mode") == "partial"
        ),
        None,
    )


def _verified_partial_items(partial, actual):
    return (partial.get("observation_complete") is True
            and partial.get("verification_matches") is True
            and partial.get("items") == actual
            and len(actual) == len(partial.get("effective_video_ids") or []))


def _assert_partial_publication_request(payload: Mapping[str, Any], event: Mapping[str, Any]) -> None:
    if event.get("publication_mode") != "partial":
        return
    requested = (payload.get("snapshot") or {}).get("requested_video_ids")
    if not isinstance(requested, list):
        raise ValueError("Partial publication requires the complete original request")
    excluded = event["excluded_items"]
    if not excluded or not event["effective_video_ids"]:
        raise ValueError("Partial publication needs exclusions and a non-empty effective target")
    hidden = {item["video_id"] for item in payload["snapshot"].get("hidden_items", [])}
    hidden.update(payload["snapshot"].get("reset_deleted_ids", []))
    if any(item["reason"] == "confirmed_deleted_hidden" and item["requested_video_id"] not in hidden
           for item in excluded):
        raise ValueError("Hidden exclusion requires a confirmed deletion in the baseline")
    positions = [item["position"] for item in excluded]
    omitted = set(positions)
    if positions != sorted(omitted) or any(not 1 <= pos <= len(requested) for pos in positions):
        raise ValueError("Excluded playlist positions must be unique, ordered original slots")
    if any(requested[item["position"] - 1] != item["requested_video_id"] for item in excluded):
        raise ValueError("Excluded playlist item does not match the original request")
    if event["effective_video_ids"] != [
        video_id for position, video_id in enumerate(requested, 1) if position not in omitted
    ]:
        raise ValueError("Effective playlist must preserve all non-excluded requested slots in order")


def _playlist_pairs(items):
    return [(row["video_id"], row["set_video_id"]) for row in items]


def _check_playlist_receipt(intent, event, used_slots):
    """Validate the same ordered changes on initial write and on recovery."""
    if not intent or intent.get("state") != "intent" or intent["seq"] != event["intent_seq"] or any(
        intent.get(key) != event.get(key) for key in ("phase", "operation", "chunk_order", "attempt")
    ):
        raise ValueError("Playlist evidence receipt does not match its intent")
    operation, items = intent["operation"], event["items"]
    if operation in {"move", "move_batch"}:
        if items != intent["items"] or _move_plan(event) != _move_plan(intent):
            raise ValueError("Move receipt does not match its intent plan/items")
    if event["state"] != "ack":
        return

    before = intent.get("before_items", [])
    if operation == "add":
        videos = [row["video_id"] for row in items]
        if videos != [row["video_id"] for row in intent["items"]] or len(set(videos)) != len(videos):
            raise ValueError("Add receipt does not match the requested video IDs")
        if any(row["set_video_id"] in used_slots for row in items):
            raise ValueError("Add receipt reuses a previously observed setVideoId")
        expected = before + items
    elif operation == "remove":
        slots = [row["set_video_id"] for row in items]
        if slots != [row["set_video_id"] for row in intent["items"]]:
            raise ValueError("Removal receipt does not match the requested slots")
        removed = set(slots)
        selected = [row for row in before if row["set_video_id"] in removed]
        if "before_items" in intent and _playlist_pairs(items) != _playlist_pairs(selected):
            raise ValueError("Removal receipt differs from the observed items")
        expected = [row for row in before if row["set_video_id"] not in removed]
    elif operation in {"move", "move_batch"}:
        expected = _playlist_items_after_moves(intent)
    else:
        return
    # Older items-only receipts remain readable, but cannot authorize a replay.
    if "before_items" not in intent and "after_items" not in event:
        return
    if "after_items" not in event or _playlist_pairs(expected) != _playlist_pairs(event["after_items"]):
        raise ValueError("Playlist receipt does not prove the intended complete order")


def _assert_receipt_matches_intent(payload: Mapping[str, Any], event: Mapping[str, Any]) -> None:
    if event["state"] not in {"ack", "ambiguous"}:
        return
    intent_seq = event["intent_seq"]
    intent = None
    addition = event["operation"] == "add" and event["state"] == "ack"
    used = set()
    if addition:
        used.update(row["set_video_id"] for row in payload.get("snapshot", {}).get("existing_items", []))
    for prior in payload.get("events", []):
        if prior.get("seq") == intent_seq:
            intent = prior
        if prior.get("intent_seq") == intent_seq and prior["state"] in {"ack", "ambiguous"}:
            raise ValueError("Playlist evidence intent already has a receipt")
        if addition:
            for field in ("before_items", "after_items"):
                used.update(row["set_video_id"] for row in prior.get(field, []))
            if prior.get("operation") == "add" and prior["state"] == "ack":
                used.update(row["set_video_id"] for row in prior["items"])
    _check_playlist_receipt(intent, event, used)


def _legacy_tail_events(payload):
    return [e for e in payload.get("events", [])
            if e.get("phase") == "reconcile_tail" and e.get("operation") == "add"]


def _legacy_tail_slots(events):
    if len(events) != 2:
        return []
    intent, receipt = events
    if (intent["state"] != "intent" or receipt["state"] != "ack"
            or receipt["intent_seq"] != intent["seq"]):
        return []
    return [row["set_video_id"] for row in receipt.get("after_items", [])]


def _assert_legacy_tail_event(payload: Mapping[str, Any], event: Mapping[str, Any]) -> None:
    claim = payload.get("claim") or {}
    tail = payload.get("tail_recovery") or {}
    if claim.get("capability") != "append_missing_last" or not isinstance(tail, Mapping):
        raise RuntimeError("Legacy tail append was not explicitly claimed")
    requested = tail.get("requested_video_ids")
    if not isinstance(requested, list) or not requested or any(
        not isinstance(video_id, str) or not video_id for video_id in requested
    ):
        raise RuntimeError("Legacy tail append request evidence is incomplete")
    operation, state = event["operation"], event["state"]
    prior_adds = _legacy_tail_events(payload)
    if operation == "add" and state == "intent":
        if prior_adds:
            raise RuntimeError("Legacy tail append already has a mutation attempt")
        before = event.get("before_items")
        if not isinstance(before, list) or len(before) != len(requested) - 1:
            raise ValueError("Legacy tail append needs the complete prefix item snapshot")
        if event.get("verification_matches") is not True:
            raise ValueError("Legacy tail prefix needs a verified strict comparison")
        items = event.get("items") or []
        if len(items) != 1 or items[0].get("video_id") != requested[-1]:
            raise ValueError("Legacy tail append may add only the requested final video")
        return
    if operation == "add" and state in {"ack", "ambiguous"}:
        # The common receipt check verifies the entire prefix and the appended slot.
        return
    if operation == "observe" and state == "verified":
        slots = _legacy_tail_slots(prior_adds)
        if not slots:
            raise RuntimeError("Legacy tail observation requires an acknowledged append")
        if event.get("observation_complete") is not True or not isinstance(
            event.get("verification_matches"), bool
        ):
            raise ValueError("Legacy tail completion needs a full comparison result")
        if event.get("verification_matches") is False and event.get("identity_review_required") is not True:
            raise ValueError("A rejected legacy tail identity needs explicit review evidence")
        observed = event.get("items") or []
        if len(observed) != len(requested):
            raise ValueError("Legacy tail completion count does not match the request")
        if [row["set_video_id"] for row in observed] != slots:
            raise ValueError("Legacy tail completion differs from the acknowledged slots")
        return
    raise RuntimeError("Legacy tail claim only permits one add and its verified observation")


def _compact_old_playlist_recovery_payloads(conn, cutoff):
    conn.execute(
        """
        UPDATE playlist_update_runs AS r SET recovery_payload_json = compact.body
        FROM (VALUES (1, %s), (0, %s)) AS compact(version, body)
        WHERE r.evidence_version = compact.version
          AND r.status NOT IN ('running', 'mutation_failed', 'recovery_required')
          AND COALESCE(r.completed_at, r.created_at)::timestamptz < CAST(%s AS timestamptz)
          AND r.recovery_payload_json <> compact.body
          AND (r.evidence_version = 1 OR r.recovery_payload_json <> '{}')
        """,
        (_playlist_json({"version": 1, "pruned": True}),
         _playlist_json({"version": 0, "manual_only": True, "pruned": True}), cutoff),
    )


def _save_playlist_items(conn, run_id, action, items, now):
    conn.executemany(
        """INSERT INTO playlist_update_items(update_run_id, action, video_id, set_video_id, item_order, created_at)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        [(run_id, action, item["video_id"], item["set_video_id"], item["position"], now) for item in items],
    )


def _requested_items(ids):
    return [{"position": i, "video_id": video, "set_video_id": ""} for i, video in enumerate(ids, 1)]


def record_playlist_update(
    *,
    playlist_id: str,
    service: str = "",
    job_name: str = "",
    requested_video_ids: Iterable[str] = (),
    existing_video_ids: Iterable[str] = (),
    existing_items: Iterable[Mapping[str, Any]] | None = None,
    hidden_items: Iterable[Mapping[str, str]] = (),
    reset_deleted_ids: list[str] | None = None,
    claim_token: str = "",
    match_started_at: str = "",
    dry_run: bool = False,
) -> str:
    requested = _playlist_ids(requested_video_ids)
    existing = _playlist_snapshot(existing_items, existing_video_ids, require_slots=True,
                                  mismatch="existing_items and existing_video_ids describe different snapshots")
    job_name = require_job_name(job_name)
    # Several completed publications of one playlist can fall within the same second.
    started = datetime.now(timezone.utc)
    now = started.isoformat(timespec="microseconds")
    item_retention_cutoff = (started - timedelta(days=31)).isoformat()
    run_id = uuid.uuid4().hex
    # An observed empty playlist still has exact evidence. Only omitted items are legacy.
    evidence_version = int(existing_items is not None)
    payload = {}
    if evidence_version:
        snapshot = {"complete": True, "existing_items": existing, "requested_video_ids": requested}
        payload = {
            "version": 1, "snapshot": snapshot,
            "claim": {"token": claim_token or uuid.uuid4().hex, "role": "publisher", "claimed_at": now},
            "events": [], "outcomes": [], "next_seq": 1,
        }
        if reset_deleted_ids is not None:
            if hidden_items or not set(reset_deleted_ids).issubset(item["video_id"] for item in existing):
                raise ValueError("Reset exclusions must belong to the complete pre-clear playlist")
            snapshot["reset_deleted_ids"] = reset_deleted_ids
        if hidden_items:
            hidden = list(hidden_items)
            slots = [item["set_video_id"] for item in hidden if item.get("set_video_id")]
            videos = {item.get("video_id") for item in hidden}
            if (len(videos) != len(hidden) or not videos.isdisjoint(item["video_id"] for item in existing)
                    or len(set(slots)) != len(slots) or not set(slots).isdisjoint(item["set_video_id"] for item in existing)):
                raise ValueError("Invalid confirmed hidden playlist items")
            for item in hidden:
                fields = ["video_id", "deletion_reason"]
                public_deletion = (item.get("source") == "youtube_playlist"
                                   and item.get("deletion_reason") == "[Deleted video]")
                if not public_deletion or "set_video_id" in item:
                    fields.append("set_video_id")
                if not all(isinstance(item.get(key), str) and item[key].strip() for key in fields):
                    raise ValueError("Invalid confirmed hidden playlist items")
            snapshot.update(hidden_items=hidden, reported_count=len(existing) + len(hidden), visible_count=len(existing))
    with connect() as conn:
        conn.execute("DELETE FROM playlist_update_items WHERE created_at::timestamptz < CAST(%s AS timestamptz)",
                     (item_retention_cutoff,))
        _compact_old_playlist_recovery_payloads(conn, item_retention_cutoff)
        conn.execute(
            """
            INSERT INTO playlist_update_runs(
                update_run_id, playlist_id, service, job_name, started_at,
                dry_run, requested_count, existing_count, status,
                completed_at, error, differences_json, match_started_at,
                evidence_version, recovery_payload_json, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'running', NULL, '', '[]', %s, %s, %s, %s)
            """,
            (run_id, playlist_id, normalized_service(service) if service else "", job_name, now,
             1 if dry_run else 0, len(requested), len(existing), match_started_at or os.environ.get("HYPE_MATCH_STARTED_AT", ""),
             evidence_version, _playlist_json(payload), now),
        )
        _save_playlist_items(conn, run_id, "existing", existing, now)
        _save_playlist_items(conn, run_id, "requested", _requested_items(requested), now)
    return run_id


def append_playlist_update_evidence(
    update_run_id: str,
    event: Mapping[str, Any],
    *,
    claim_token: str,
    expected_state_fingerprint: str = "",
) -> dict[str, Any]:
    """Commit one intent/receipt before the publisher advances to its next side effect."""
    normalized = _normalize_playlist_evidence_event(event)
    now = utc_now_iso()

    def save(conn):
        run, payload, complete = _locked_playlist_update_run(
            conn, update_run_id, ACTIVE_PLAYLIST_UPDATE_STATUSES, expected_state_fingerprint, "append",
        )
        if not complete:
            claim = payload.get("claim") or {}
            phase = normalized["phase"]
            observation = phase == "reconcile" and normalized["operation"] in {"observe", "finalize"}
            tail = phase == "reconcile_tail" and claim.get("capability") == "append_missing_last"
            if int(run["evidence_version"] or 0) != 0 or claim.get("role") != "reconcile" or not (observation or tail):
                raise RuntimeError("Playlist update has no complete recovery evidence")
            if not expected_state_fingerprint:
                raise RuntimeError("Legacy evidence append requires the exact state fingerprint")
        _require_playlist_claim(payload, claim_token)
        _assert_partial_publication_request(payload, normalized)
        _assert_receipt_matches_intent(payload, normalized)
        if not complete and normalized["phase"] == "reconcile_tail":
            _assert_legacy_tail_event(payload, normalized)
        stored = _append_payload_entry(payload, "events", normalized, now)
        fingerprint = _save_playlist_evidence(conn, run, payload)
        return {**stored, "state_fingerprint": fingerprint}

    # Retry only the database write for a provider-confirmed edit.
    for attempt in range(2):
        saved = None
        try:
            with connect() as conn:
                saved = save(conn)
            return saved
        except (OperationalError, InterfaceError):
            if normalized["state"] != "ack":
                raise
            if saved is not None:
                # COMMIT may have succeeded even if its response was lost.
                current = get_playlist_update_run(update_run_id, read_only=True)
                if current and current["state_fingerprint"] == saved["state_fingerprint"]:
                    return saved
            if attempt:
                raise
            LOG.warning("Retrying database receipt for playlist update %s, intent %d",
                        update_run_id, normalized["intent_seq"])


def claim_playlist_update_recovery(
    update_run_id: str,
    *,
    expected_claim_token: str,
    workers_quiescent: bool,
    attestation: str,
    expected_state_fingerprint: str = "",
    expected_statuses: Iterable[str] = ACTIVE_PLAYLIST_UPDATE_STATUSES,
    allow_reclaim: bool = False,
    append_missing_last: bool = False,
) -> dict[str, Any]:
    """Fence the old DB writer after an operator has stopped all publisher workers."""
    attestation = str(attestation or "").strip()
    if not workers_quiescent or not attestation:
        raise ValueError("Recovery claim requires an explicit worker-quiescence attestation")
    expected = set(expected_statuses)
    if not expected or not expected <= ACTIVE_PLAYLIST_UPDATE_STATUSES:
        raise ValueError("Recovery claim expected statuses must be active statuses")
    now = utc_now_iso()
    with connect() as conn:
        run, payload, complete = _locked_playlist_update_run(
            conn, update_run_id, expected, expected_state_fingerprint, "recovery claim",
        )
        current_claim = payload.get("claim") or {}
        if complete:
            if append_missing_last:
                raise ValueError("Tail append is only available for explicitly reviewed legacy audits")
            _require_playlist_claim(payload, expected_claim_token)
        else:
            if int(run["evidence_version"] or 0) != 0:
                raise RuntimeError("Malformed recovery evidence cannot be claimed")
            if not expected_state_fingerprint:
                raise RuntimeError("Legacy recovery claim requires the exact observed state fingerprint")
            if current_claim:
                _require_playlist_claim(payload, expected_claim_token)
            elif expected_claim_token:
                raise RuntimeError("Legacy recovery claim token does not match the unclaimed state")
            payload.setdefault("version", 0)
            payload.setdefault("manual_only", True)
            payload.setdefault("events", [])
            payload.setdefault("outcomes", [])
            payload.setdefault("next_seq", 1)
        if current_claim.get("role") == "reconcile" and not allow_reclaim:
            raise RuntimeError("A recovery worker already owns this playlist update")
        if append_missing_last:
            rows = conn.execute(
                """SELECT video_id, item_order FROM playlist_update_items
                   WHERE update_run_id = %s AND action = 'requested' ORDER BY item_order""", (update_run_id,),
            ).fetchall()
            requested = [str(item["video_id"] or "") for item in rows]
            if (not requested or not all(requested) or len(requested) != int(run["requested_count"] or 0)
                    or any(int(row["item_order"] or 0) != i for i, row in enumerate(rows, 1))):
                raise RuntimeError("Legacy tail append requires the complete ordered request")
            tail = payload.get("tail_recovery")
            if tail and tail.get("requested_video_ids") != requested:
                raise RuntimeError("Legacy tail append request evidence changed")
            payload["tail_recovery"] = {"capability": "append_missing_last", "requested_video_ids": requested,
                                        "requested_count": len(requested)}

        token = uuid.uuid4().hex
        payload["claim"] = {"token": token, "role": "reconcile", "claimed_at": now, "attestation": attestation}
        if append_missing_last or current_claim.get("capability") == "append_missing_last":
            payload["claim"]["capability"] = "append_missing_last"
        event = _append_payload_entry(payload, "events", {
            "phase": "reconcile", "operation": "observe", "state": "intent",
            "chunk_order": 0, "attempt": 1, "items": [], "attestation": attestation,
        }, now)
        fingerprint = _save_playlist_evidence(conn, run, payload)
    return {"update_run_id": update_run_id, "claim_token": token, "event": event, "state_fingerprint": fingerprint}


def _check_legacy_tail_finish(payload, outcome):
    status, actual = outcome["status"], outcome["actual"]
    complete = outcome["observation_complete"]
    events = payload.get("events", [])
    if status == "recovery_required":
        return
    if status != "published":
        superseded = status == "verification_failed" and complete and any(
            e.get("phase") == "reconcile" and e.get("operation") == "observe"
            and e.get("state") == "verified" and e.get("observation_complete") is True
            and e.get("reconciliation_action") == "superseded_by_new_daily_sync"
            and e.get("items") == actual for e in events
        )
        if not superseded:
            raise RuntimeError("Legacy tail recovery may only publish or remain pending")
        return

    verified = next((e for e in reversed(events) if isinstance(e, Mapping)
                     and e.get("phase") == "reconcile_tail" and e.get("operation") == "observe"
                     and e.get("state") == "verified" and e.get("observation_complete") is True
                     and e.get("verification_matches") is True), None)
    if not verified or not complete:
        raise RuntimeError("Legacy tail publish needs a fresh complete verified observation")
    slots = _legacy_tail_slots(_legacy_tail_events(payload))
    if not slots or slots != [row["set_video_id"] for row in actual]:
        raise RuntimeError("Legacy tail finish requires the acknowledged slots")
    if verified.get("items") != actual:
        raise RuntimeError("Legacy tail finish does not match its verified observation")


def _preserve_legacy_outcome(run, payload, now):
    payload.setdefault("version", 0)
    payload.setdefault("manual_only", True)
    if not payload.get("outcomes") and (
        run["status"] in {"mutation_failed", "recovery_required"} or run["error"]
        or (run["differences_json"] or "[]") != "[]"
    ):
        _append_payload_entry(payload, "outcomes", {
            "status": run["status"], "error": str(run["error"] or ""), "differences": _playlist_differences(run),
            "actual": [], "observation_complete": False, "preserved_legacy_state": True,
        }, str(run["completed_at"] or run["created_at"] or now))


def finish_playlist_update(
    update_run_id: str,
    *,
    status: str,
    actual_video_ids: Iterable[str] = (),
    actual_items: Iterable[Mapping[str, Any]] | None = None,
    observation_complete: bool | None = None,
    error: str = "",
    differences: Iterable[Any] = (),
    claim_token: str = "",
    expected_statuses: Iterable[str] = ACTIVE_PLAYLIST_UPDATE_STATUSES,
    expected_state_fingerprint: str = "",
    restore_verified: bool | None = None,
    identity_review_required: bool | None = None,
) -> dict[str, Any]:
    """Advance an audit while preserving every observed outcome in recovery evidence."""
    if status not in PLAYLIST_UPDATE_STATUSES:
        raise ValueError(f"Unsupported playlist update status: {status}")
    if identity_review_required is True and status != "recovery_required":
        raise ValueError("Identity review must remain in recovery_required status")
    expected = set(expected_statuses)
    if not expected:
        raise ValueError("finish_playlist_update requires expected statuses")
    actual = _playlist_snapshot(actual_items, actual_video_ids, require_slots=observation_complete is not False,
                                mismatch="actual_items and actual_video_ids describe different observations")
    complete = actual_items is not None if observation_complete is None else bool(observation_complete)
    if complete and actual_items is None:
        raise ValueError("A complete observation requires actual_items with setVideoIds")
    outcome = {
        "status": status, "error": str(error or ""), "differences": list(differences),
        "actual": actual, "observation_complete": complete,
    }
    now = utc_now_iso()
    with connect() as conn:
        run, payload, exact = _locked_playlist_update_run(conn, update_run_id, expected,
                                                         expected_state_fingerprint, "finish")
        if int(run["evidence_version"] or 0) == 1:
            if not exact:
                raise RuntimeError("Playlist update recovery evidence is incomplete")
            _require_playlist_claim(payload, claim_token)
            partial = _latest_partial_publication(payload)
            if partial and status in {"published", "skipped_current"}:
                if not complete or not _verified_partial_items(partial, actual):
                    raise RuntimeError("Partial publication needs a complete verified effective playlist observation")
            hidden = payload["snapshot"].get("hidden_items")
            if complete and hidden:
                outcome.update(visible_count=len(actual), reported_count=len(actual) + len(hidden))
        else:
            claim = payload.get("claim") or {}
            if (run["status"] != "running" or claim) and not expected_state_fingerprint:
                raise RuntimeError("Legacy recovery finalization requires the exact observed state fingerprint")
            if claim:
                _require_playlist_claim(payload, claim_token)
            if claim.get("capability") == "append_missing_last":
                _check_legacy_tail_finish(payload, outcome)
            _preserve_legacy_outcome(run, payload, now)
        if restore_verified is not None:
            outcome["restore_verified"] = bool(restore_verified)
        if identity_review_required is not None:
            outcome["identity_review_required"] = bool(identity_review_required)
        _append_payload_entry(payload, "outcomes", outcome, now)
        conn.execute(
            "DELETE FROM playlist_update_items WHERE update_run_id = %s AND action = 'actual'",
            (update_run_id,),
        )
        _save_playlist_items(conn, update_run_id, "actual", actual, now)
        body = _playlist_json(payload)
        result = conn.execute(
            """UPDATE playlist_update_runs
               SET status = %s, completed_at = %s, error = %s, differences_json = %s, recovery_payload_json = %s
               WHERE update_run_id = %s AND status = %s RETURNING *""",
            (status, None if status == "running" else now, outcome["error"], _playlist_json(outcome["differences"]),
             body, update_run_id, run["status"]),
        ).fetchone()
        if not result or result["status"] != status or result["recovery_payload_json"] != body:
            raise RuntimeError("Playlist update status changed during finish")
    return dict(result)


def _hydrate_playlist_update_result(conn, row):
    if not row:
        return None
    result = dict(row)
    payload = _decode_recovery_payload(result.get("recovery_payload_json"))
    complete = _playlist_payload_is_complete(result, payload)
    grouped = {"requested": [], "existing": [], "actual": []}
    # A complete snapshot and its last outcome outlive the 31-day item rows.
    outcomes = payload.get("outcomes") or []
    has_outcome = complete and bool(outcomes) and isinstance(outcomes[-1], Mapping)
    if not has_outcome:
        rows = conn.execute(
            """SELECT action, video_id, set_video_id, item_order FROM playlist_update_items
               WHERE update_run_id = %s ORDER BY action, item_order""", (result["update_run_id"],),
        )
        for item in rows:
            grouped.setdefault(item["action"], []).append({
                "position": int(item["item_order"]), "video_id": item["video_id"],
                "set_video_id": item["set_video_id"] or "",
            })
    if complete:
        snapshot = payload["snapshot"]
        grouped["requested"] = _requested_items(snapshot["requested_video_ids"])
        grouped["existing"] = list(snapshot["existing_items"])
        if has_outcome:
            grouped["actual"] = list(outcomes[-1].get("actual") or [])
    for action, values in grouped.items():
        result[f"{action}_items"] = values
        result[f"{action}_video_ids"] = [item["video_id"] for item in values]
    result["recovery_payload"] = payload
    partial = _latest_partial_publication(payload)
    result["publication_mode"] = "partial" if partial else "full"
    result["effective_video_ids"] = list(partial["effective_video_ids"]) if partial else list(result["requested_video_ids"])
    result["excluded_items"] = list(partial["excluded_items"]) if partial else []
    result["partial_verified"] = bool(
        partial
        and result["status"] in {"published", "skipped_current"}
        and _verified_partial_items(partial, grouped["actual"])
    )
    result["evidence_complete"] = complete
    result["recovery_capability"] = "exact" if complete else "manual_only"
    result["claim_token"] = str((payload.get("claim") or {}).get("token") or "")
    result["state_fingerprint"] = _playlist_update_state_fingerprint(result)
    evidence_issues: list[str] = []
    if not complete:
        if int(result.get("evidence_version") or 0) != 1:
            evidence_issues.append("legacy_evidence_version")
        for action, expected_count in (
            ("requested", int(result.get("requested_count") or 0)),
            ("existing", int(result.get("existing_count") or 0)),
        ):
            values = grouped[action]
            if len(values) != expected_count:
                evidence_issues.append(f"{action}_count_mismatch")
            elif [item["position"] for item in values] != list(range(1, len(values) + 1)):
                evidence_issues.append(f"{action}_positions_incomplete")
        if grouped["existing"] and any(not item["set_video_id"] for item in grouped["existing"]):
            evidence_issues.append("existing_set_video_ids_missing")
    result["evidence_issues"] = evidence_issues
    entries = [*payload.get("events", []), *payload.get("outcomes", [])]
    last_review = max(
        (row for row in reversed(entries) if isinstance(row, Mapping) and "identity_review_required" in row),
        key=lambda row: int(row.get("seq") or 0), default={},
    )
    result["identity_review_required"] = bool(last_review.get("identity_review_required"))
    result["restore_verified"] = any(row.get("restore_verified") for row in entries if isinstance(row, Mapping))
    result["differences"] = _playlist_differences(result)
    return result


def get_playlist_update_run(update_run_id: str, *, read_only: bool = True) -> dict[str, Any] | None:
    with connect(read_only=read_only) as conn:
        row = conn.execute("SELECT * FROM playlist_update_runs WHERE update_run_id = %s", (update_run_id,)).fetchone()
        return _hydrate_playlist_update_result(conn, row)


def get_last_verified_playlist(playlist_id):
    with connect(read_only=True) as conn:
        row = conn.execute(
            """SELECT recovery_payload_json FROM playlist_update_runs WHERE playlist_id = %s
               AND dry_run = 0 AND status IN ('published', 'skipped_current') AND evidence_version = 1
               ORDER BY completed_at DESC, created_at DESC LIMIT 1""", (playlist_id,),
        ).fetchone()
    payload = _decode_recovery_payload(row["recovery_payload_json"]) if row else {}
    outcome = (payload.get("outcomes") or [{}])[-1]
    if not outcome.get("observation_complete"):
        return [], []
    return outcome["actual"], payload["snapshot"].get("hidden_items", [])


def get_pending_playlist_recovery(
    playlist_id: str, *, service: str = "", job_name: str = "", match_started_at: str = "",
) -> dict[str, Any] | None:
    """Do not retire an active claim for an obsolete chart."""
    with connect(read_only=True) as conn:
        if match_started_at:
            runs = conn.execute(
                """WITH completed AS (
                       SELECT reference_period, started_at FROM match_runs
                       WHERE service = %s AND job_name = %s AND status = 'completed' AND completed_at IS NOT NULL
                   )
                   SELECT started_at FROM completed WHERE reference_period = (SELECT MAX(reference_period) FROM completed)""",
                (normalized_service(service), job_name),
            )
            # Standalone collectors use compact UTC timestamps, scheduled runs use ISO offsets.
            latest = max((row["started_at"] for row in runs), key=datetime.fromisoformat, default=None)
            if latest != match_started_at:
                raise ValueError("Publication needs the latest completed chart for this task")
        row = conn.execute(
            """SELECT * FROM playlist_update_runs
               WHERE playlist_id = %s AND status IN ('running', 'mutation_failed', 'recovery_required')
               ORDER BY started_at DESC, created_at DESC LIMIT 1""", (playlist_id,),
        ).fetchone()
        return _hydrate_playlist_update_result(conn, row)


def get_bulk_cached_matches(
    conn: Any,
    service: str,
    tracks: Iterable[Any],
    *,
    metadata_resolver: Any = None,
    read_only: bool = False,
) -> dict[str, dict[str, Any]]:
    """Return the first verified match per song, giving manual choices precedence."""
    service = normalized_service(service)
    rows = []
    track_keys = {}
    lookup_keys = []
    for track in tracks:
        row = row_dict(track)
        sid = normalize_song_id(service, row)
        if not sid:
            continue
        rows.append((sid, row))
        keys = [key for key, _ in _metadata_lookup_key_scores(row, 1.0)]
        track_keys[sid] = keys
        lookup_keys.extend(keys)
    if not rows:
        return {}

    lookup_to_uid = _metadata_owners(conn, lookup_keys)
    overrides, song_to_uid, video_to_uid, tracks_dict = _track_bindings(
        conn, service, track_keys, lookup_uids=lookup_to_uid.values(),
    )
    sql = """
        SELECT ps.track_uid, tl.service, tl.song_id, tl.album_id, tl.title_ko, tl.artist_ko, tl.album_ko,
               tl.title_en, tl.artist_en, tl.album_en, tl.artwork_url
        FROM platform_song_ids ps
        JOIN track_list tl ON tl.service = ps.service AND tl.song_id = ps.song_id
        WHERE ps.track_uid IN
    """
    order = " ORDER BY CASE tl.service WHEN 'apple' THEN 0 WHEN 'melon' THEN 1 WHEN 'spotify' THEN 2 ELSE 3 END"
    uid_to_metas = {}
    for row in _rows_by_in(conn, sql, tracks_dict, suffix=order):
        uid_to_metas.setdefault(row["track_uid"], []).append(dict(row))

    def make_cache_dict(track_uid, incoming, manual_action, cache_origin, lookup_key=""):
        track = tracks_dict.get(track_uid)
        if not track or not track.get("canonical_yt_video_id"):
            return None
        metas = uid_to_metas.get(track_uid) or []
        meta = next(
            (row for row in metas if incoming and _metadata_rows_equivalent(incoming, row)),
            metas[0] if metas else None,
        )

        out = {
            "video_id": track["canonical_yt_video_id"],
            "yt_title": track["yt_title"] or "",
            "yt_artist": track["yt_artist"] or "",
            "yt_album": track["yt_album"] or "",
            "score": float(track["best_score"] or 1.0),
            "title_score": 1.0,
            "artist_score": 1.0,
            "album_score": 1.0,
            "yt_result_type": "song",
            "query": f"db_cache:{cache_origin}",
            "status": "manual_override" if cache_origin == "manual" else "cached_match",
            "cache_origin": cache_origin,
            "track_uid": track_uid,
            "lookup_key": lookup_key,
            "manual_action": manual_action,
        }
        if meta:
            out.update({
                "title": meta.get("title_ko") or meta.get("title_en") or "",
                "artist": meta.get("artist_ko") or meta.get("artist_en") or "",
                "album": meta.get("album_ko") or meta.get("album_en") or "",
                "artwork_url": meta.get("artwork_url") or "",
            })
        return out

    resolver_memo: dict[str, dict[str, str] | None] = {}

    def resolved_video_metadata(video_id: str) -> dict[str, str] | None:
        if not metadata_resolver:
            return None
        if video_id in resolver_memo:
            return resolver_memo[video_id]
        raw = metadata_resolver(video_id)
        if not isinstance(raw, dict) or str(raw.get("video_id") or "").strip() != video_id:
            resolver_memo[video_id] = None
            return None
        keys = (
            "video_id", "title", "artist", "album",
            "title_ko", "title_en", "artist_ko", "artist_en", "album_ko", "album_en",
        )
        resolved = {
            key: (str(raw.get(key) or "").strip() if isinstance(raw.get(key), str) else "")
            for key in keys
        }
        if not _metadata_variants(resolved):
            resolver_memo[video_id] = None
            return None
        resolver_memo[video_id] = resolved
        return resolved

    def refresh_resolved_canonical_metadata(
        track_uid: str,
        video_id: str,
        resolved: dict[str, str],
        incoming: dict[str, Any],
    ) -> None:
        track = tracks_dict.get(track_uid)
        if not track or str(track.get("canonical_yt_video_id") or "") != video_id:
            return
        resolved_rows = [
            {"title": resolved.get("title"), "artist": resolved.get("artist"), "album": resolved.get("album")},
            {"title": resolved.get("title_en"), "artist": resolved.get("artist_en"), "album": resolved.get("album_en")},
            {"title": resolved.get("title_ko"), "artist": resolved.get("artist_ko"), "album": resolved.get("album_ko")},
        ]
        chosen = next(
            (row for row in resolved_rows if _metadata_rows_equivalent(incoming, row)),
            resolved_rows[0],
        )
        title = str(chosen.get("title") or "")
        artist = str(chosen.get("artist") or "")
        album = str(chosen.get("album") or "")
        values = (title, artist, album)
        current = tuple(str(track.get(key) or "") for key in ("yt_title", "yt_artist", "yt_album"))
        verified_key = _yt_metadata_verified_key(video_id, title, artist, album)
        marker_matches = str(track.get("yt_metadata_verified_key") or "") == verified_key
        if values == current and marker_matches:
            return
        if not read_only:
            conn.execute(
                """
                UPDATE tracks
                SET yt_title = %s, yt_artist = %s, yt_album = %s,
                    yt_metadata_verified_key = %s, updated_at = %s
                WHERE track_uid = %s AND canonical_yt_video_id = %s
                """,
                (*values, verified_key, utc_now_iso(), track_uid, video_id),
            )
        track.update({
            "yt_title": title,
            "yt_artist": artist,
            "yt_album": album,
            "yt_metadata_verified_key": verified_key,
        })

    def verify_cache_in_memory(track_uid, sid, incoming):
        # An existing binding cannot verify itself.
        candidates = [meta for meta in uid_to_metas.get(track_uid, ())
                      if (normalized_service(meta["service"]), meta["song_id"]) != (service, sid)]
        if any(_metadata_rows_equivalent(incoming, candidate) for candidate in candidates):
            return "valid"
        if candidates:
            return "conflict"

        track = tracks_dict.get(track_uid) or {}
        video_id = str(track.get("canonical_yt_video_id") or "")
        canonical = {
            "title": track.get("yt_title") or "",
            "artist": track.get("yt_artist") or "",
            "album": track.get("yt_album") or "",
        }
        verified_key = _yt_metadata_verified_key(video_id, canonical["title"], canonical["artist"], canonical["album"])
        if track.get("yt_metadata_verified_key") == verified_key and _metadata_variants(canonical):
            return "valid" if _metadata_rows_equivalent(incoming, canonical) else "conflict"
        resolved = resolved_video_metadata(video_id) if video_id else None
        if not resolved:
            return "unknown"
        if not _metadata_rows_equivalent(incoming, resolved):
            return "conflict"
        refresh_resolved_canonical_metadata(track_uid, video_id, resolved, incoming)
        return "valid"

    logged_rejections: set[tuple[str, str, str]] = set()

    def log_cache_rejection(song_id: str, track_uid: str, state: str) -> None:
        key = (song_id, track_uid, state)
        if key in logged_rejections:
            return
        logged_rejections.add(key)
        if state == "conflict":
            LOG.warning(
                "Cache rejected for %s:%s due to metadata/version mismatch",
                service,
                song_id,
            )
        else:
            LOG.warning(
                "Cache unavailable for %s:%s because canonical metadata verification is incomplete",
                service,
                song_id,
            )

    def manual_match(override, action, incoming):
        target = override.get("target_track_uid") or ""
        base = dict(cache_origin="manual", track_uid=target, lookup_key="", manual_action=action)
        if action in {"block", "manual_blocked"}:
            return dict(base, status="manual_blocked")
        video_id = override.get("canonical_yt_video_id")
        if video_id:
            owner = video_to_uid.get(video_id)
            if not owner:
                return dict(base, video_id=video_id, score=1.0, status="manual_override", query="manual_override")
            cached = make_cache_dict(owner, incoming, action, "manual")
            if cached:
                if cached["video_id"] != video_id:
                    cached.update(yt_title="", yt_artist="", yt_album="")
                cached.update(video_id=video_id, query="manual_override")
                return cached
        if target:
            return make_cache_dict(target, incoming, action, "manual")

    results = {}
    for sid, incoming in rows:
        override = overrides.get(sid) or {}
        action = str(override.get("action") or "").lower()
        if override:
            cached = manual_match(override, action, incoming)
            if cached:
                results[sid] = cached
                continue

        candidates = [(song_to_uid.get(sid), "service_song_id", "")]
        candidates.extend((lookup_to_uid.get(key), "metadata_lookup", key) for key in track_keys[sid])
        for uid, origin, key in candidates:
            if not tracks_dict.get(uid, {}).get("canonical_yt_video_id"):
                continue
            state = verify_cache_in_memory(uid, sid, incoming)
            if state == "valid":
                results[sid] = make_cache_dict(uid, incoming, action, origin, key)
                break
            log_cache_rejection(sid, uid, state)

    return results
