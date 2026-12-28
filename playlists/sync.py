from __future__ import annotations

import atexit
from bisect import bisect_left
import json
import logging
import os
import re
import time
import unicodedata
import uuid
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from psycopg2.extras import DictCursor, Json, execute_values
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicServerError

from playlists import substitution
from playlists.recording_language import RecordingLanguage, normalize_edition_labels
from playlists.substitution import normalize_title as _normalize_substitution_title

from hype_db import schema as hype_db_schema
from hype_db.common import (
    _clean_track_text,
    _move_playlist_slot,
    load_dotenv as load_dotenv,
    normalized_service,
    has_version_mismatch,
    strip_content_rating_version_markers,
    version_signature,
)

try:
    from ytmusicapi.auth.oauth import OAuthCredentials
except ImportError:  # pragma: no cover - compatibility with older ytmusicapi.
    OAuthCredentials = None


LOG = logging.getLogger("ytmusic_playlist_sync")


def _read_metadata_with_retry(read, *args, **kwargs):
    # Only metadata reads may be replayed; playlist mutations keep their own receipts.
    for attempt in range(3):
        try:
            return read(*args, **kwargs)
        except (json.JSONDecodeError, requests.RequestException, YTMusicServerError, TimeoutError) as exc:
            if attempt == 2:
                raise
            LOG.warning("YouTube metadata read failed (%s); retrying (%d/3)",
                        type(exc).__name__, attempt + 2)
            time.sleep(attempt + 1)


def _log_ytmusic_response(response, *args, **kwargs):
    path = urlsplit(response.url).path
    if not path.startswith("/youtubei/"):
        return
    try:
        json.loads(response.content)
        valid_json = True
    except (ValueError, UnicodeError):
        valid_json = False
    if response.status_code >= 400 or not valid_json:
        # Never log URLs with query strings, cookies, headers, or response bodies.
        LOG.warning("YouTube response: endpoint=%s http=%s content_type=%s bytes=%d json=%s",
                    path, response.status_code, response.headers.get("Content-Type", ""),
                    len(response.content), valid_json)


def get_resilient_session(
    retries: int = 3, backoff_factor: float = 0.3, *,
    allowed_methods: frozenset[str] = Retry.DEFAULT_ALLOWED_METHODS,
) -> requests.Session:
    """
    자동 재시도와 백오프가 탑재된 HTTP Session 객체 생성.
    """
    session = requests.Session()
    retry_policy = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=backoff_factor,
        allowed_methods=allowed_methods,
        status_forcelist=(429, 500, 502, 503, 504),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_policy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


@lru_cache(maxsize=8192)
def normalize_text(value: str) -> str:
    """Drop YouTube channel suffixes only for matching, never for stored metadata keys."""
    value = unicodedata.normalize("NFKC", value).lower()
    return _clean_track_text(re.sub(r"\s*-\s*(topic|주제)\b.*$", " ", value, flags=re.IGNORECASE))


def artist_name_key(value: str) -> str:
    """Keep punctuation and whole artist credits when looking up reviewed names."""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


_GUEST_CREDIT = re.compile(r"\b(?:feat(?:uring)?|ft|duet)\b|피[처쳐]링|듀엣|[\[(（]\s*with\b", re.I)


@dataclass(frozen=True)
class VerifiedSoloArtist:
    names: tuple[str, ...]
    name_keys: frozenset[str]
    ambiguous: frozenset[str]
    channel_id: str
    source_songs: frozenset[tuple[str, str]]

    @classmethod
    def from_evidence(cls, item):
        names = tuple(item["names"])
        keys = frozenset(map(artist_name_key, names))
        ambiguous = frozenset(map(artist_name_key, item.get("ambiguous_names", [])))
        channel = item["youtube_channel_id"]
        source_songs = set()
        for service, artist in item["catalog"].items():
            if service not in {"apple", "spotify"} or not artist["artist_id"] or not artist["recordings"]:
                raise ValueError("Missing catalog artist or recordings")
            for recording in artist["recordings"]:
                if (not recording["song_id"] or not recording["youtube_video_id"]
                        or (service == "apple" and not recording["isrc"])):
                    raise ValueError("Missing verified recording identifiers")
                source_songs.add((service, recording["song_id"]))
        if (len(keys) < 2 or "" in keys or not ambiguous <= keys
                or not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel) or not source_songs):
            raise ValueError("Incomplete verified artist evidence")
        return cls(names, keys, ambiguous, channel, frozenset(source_songs))

    def owns_credit(self, credits):
        if not isinstance(credits, list) or len(credits) != 1:
            return False
        artist = credits[0]
        return (isinstance(artist, dict) and artist.get("id") == self.channel_id
                and artist_name_key(artist.get("name") or "") in self.name_keys)

    def accepts(self, result, details):
        if ytmusic_result_type(result.get("resultType")) != "song" or not self.owns_credit(result.get("artists")):
            return False
        # Album-level credits can omit guests on an individual track.
        if "album_track_credits" in result and not self.owns_credit(result["album_track_credits"]):
            return False
        return all(
            artist_name_key(name) in self.name_keys
            for name in (details.get("artist_ko"), details.get("artist_en")) if name
        ) and not any(_GUEST_CREDIT.search(title or "") for title in (
            result.get("title"), details.get("title_ko"), details.get("title_en")
        ))


class AliasManager:
    """
    플랫폼별로 다른 아티스트/곡명/앨범명 표기법을 관리합니다.
    matching_alias.json의 설정을 기반으로 하며, overrides를 통해 특정 곡을 강제 매칭할 수 있습니다.
    """
    def __init__(self, path: str | Path | None = None):
        self.artist_map: dict[str, list[str]] = {}
        self.solo_artists: dict[str, VerifiedSoloArtist] = {}
        self.music_distributors: dict[str, str] = {}
        self.title_map: dict[str, list[str]] = {}
        self.album_map: dict[str, list[str]] = {}
        self.overrides: dict[str, str] = {}

        if path is None:
            path = Path(__file__).resolve().parents[1] / "config" / "matching_alias.json"
        self.load(path)

    def load(self, path: str | Path):
        self.solo_artists.clear()
        self.music_distributors.clear()
        p = Path(path)
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            self.music_distributors = dict(data.get("music_distributors", {}))
            self._build_map(data.get("artists", []), self.artist_map)
            self._build_map(data.get("titles", []), self.title_map)
            self._build_map(data.get("albums", []), self.album_map)

            # Overrides 조회 시 정확한 비교를 위해 키를 정규화하여 저장
            self.overrides = {}
            for raw_key, video_id in data.get("overrides", {}).items():
                if "|" in raw_key:
                    parts = raw_key.split("|")
                    norm_key = "|".join(normalize_text(p) for p in parts)
                    self.overrides[norm_key] = video_id
                else:
                    self.overrides[normalize_text(raw_key)] = video_id
            solo_artists = {}
            for item in data.get("verified_single_artists", []):
                group = VerifiedSoloArtist.from_evidence(item)
                if group.name_keys.intersection(solo_artists):
                    raise ValueError("Conflicting verified artist names")
                solo_artists.update(dict.fromkeys(group.name_keys, group))
            self.solo_artists = solo_artists
        except Exception as e:
            LOG.warning("Failed to load alias file %s: %s", path, e)

    def _build_map(self, clusters: list[list[str]], target_map: dict[str, list[str]]):
        for cluster in clusters:
            cleaned_cluster = [c.strip() for c in cluster if c.strip()]
            for item in cleaned_cluster:
                key = normalize_text(item)
                if key:
                    target_map[key] = list(set(target_map.get(key, []) + cleaned_cluster))

    def get_variants(self, value: str, category: str) -> list[str]:
        if not value:
            return []
        key = normalize_text(value)
        mapping = getattr(self, f"{category}_map", {})
        # Return a copy to prevent mutation of the cached alias mapping
        return list(mapping.get(key, [value]))

    def solo_artist(self, track, track_ko):
        group = self.solo_artists.get(artist_name_key(track.artist or ""))
        if group is None:
            return None
        views = [track] if track_ko is None else [track, track_ko]
        keys = {artist_name_key(view.artist) for view in views if view.artist}
        if not keys <= group.name_keys or any(_GUEST_CREDIT.search(view.title) for view in views):
            return None
        if keys <= group.ambiguous and (track.service, track.song_id) not in group.source_songs:
            return None
        return group


ALIASES = AliasManager()

# Global cache for dynamically resolved artist names (bilingual matching)
ARTIST_ID_CACHE: dict[str, list[str]] = {}
_YTMUSIC_EN_INSTANCE: YTMusic | None = None

def get_ytmusic_en(yt_ko: YTMusic) -> YTMusic:
    global _YTMUSIC_EN_INSTANCE
    if _YTMUSIC_EN_INSTANCE is None:
        try:
            yt_en = YTMusic(language="en")
            yt_en.headers.update(yt_ko.headers)
            yt_en.headers.update({"Accept-Language": "en-US,en;q=0.9"})
            _YTMUSIC_EN_INSTANCE = yt_en
        except Exception as e:
            LOG.warning("Failed to clone English YTMusic instance: %s", e)
            _YTMUSIC_EN_INSTANCE = yt_ko
    return _YTMUSIC_EN_INSTANCE

@dataclass
class SourceTrack:
    """
    동기화 소스(Apple, Spotify, Melon 등)로부터 수집된 원본 곡 정보를 저장하는 클래스입니다.
    유튜브 뮤직 검색 및 매칭의 기준 데이터로 활용됩니다.
    """
    rank: int
    title: str
    artist: str
    service: str = ""
    album: str = ""
    source: str = "track_lockup"
    artwork_url: str = ""
    song_id: str = ""
    album_id: str = ""
    locale: str = ""


@dataclass
class MatchResult:
    """
    유튜브 뮤직 검색 및 매칭 결과를 담는 데이터 클래스입니다.
    소스 서비스의 메타데이터와 유튜브에서 검색된 실제 정보,
    그리고 매칭의 신뢰도를 나타내는 각종 점수들을 포함합니다.
    """
    rank: int
    title: str
    artist: str
    album: str
    service: str = ""
    title_en: str = ""      # 영문 곡 제목 (매칭 보조용)
    artist_en: str = ""     # 영문 아티스트 명 (매칭 보조용)
    album_en: str = ""      # 영문 앨범 명 (매칭 보조용)
    title_ko: str = ""      # 국문 곡 제목 (매칭 보조용)
    artist_ko: str = ""     # 국문 아티스트 명 (매칭 보조용)
    album_ko: str = ""      # 국문 앨범 명 (매칭 보조용)
    song_id: str = ""       # 내부 표준 소스 곡 ID
    album_id: str = ""
    artwork_url: str = ""   # 앨범 아트워크 이미지 URL
    video_id: str | None = None # 매칭된 유튜브 뮤직 비디오 ID
    yt_title: str = ""      # 유튜브 검색 결과 제목
    yt_artist: str = ""     # 유튜브 검색 결과 아티스트
    yt_album: str = ""      # 유튜브 검색 결과 앨범
    score: float = 0.0      # 최종 합산 매칭 점수
    title_score: float = 0.0 # 제목 유사도 점수
    artist_score: float = 0.0 # 아티스트 유사도 점수
    album_score: float = 0.0 # 앨범 유사도 점수
    yt_result_type: str = "" # 결과 타입 (song, video 등)
    query: str = ""         # 매칭에 사용된 검색 쿼리
    status: str = "failed"  # 매칭 상태 (matched, failed, proxy_matched 등)


def localized_source_fields(
    track: SourceTrack,
    track_ko: SourceTrack | None = None,
    *,
    previous: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Map source metadata to language-specific fields without guessing a locale."""
    previous = previous or {}
    if track.locale.lower().startswith("ko"):
        korean = track_ko or track
        return {
            "title_en": str(previous.get("title_en") or ""),
            "artist_en": str(previous.get("artist_en") or ""),
            "album_en": str(previous.get("album_en") or ""),
            "title_ko": korean.title,
            "artist_ko": korean.artist,
            "album_ko": korean.album,
        }

    return {
        "title_en": track.title,
        "artist_en": track.artist,
        "album_en": track.album,
        "title_ko": track_ko.title if track_ko else str(previous.get("title_ko") or ""),
        "artist_ko": track_ko.artist if track_ko else str(previous.get("artist_ko") or ""),
        "album_ko": track_ko.album if track_ko else str(previous.get("album_ko") or ""),
    }


def match_from_prev(
    track: SourceTrack,
    prev: dict[str, Any],
    *,
    track_ko: SourceTrack | None = None,
    status: str = "cached_match",
) -> MatchResult:
    """Build a MatchResult reusing data from a previous match (cache or proxy)."""
    localized = localized_source_fields(track, track_ko, previous=prev)
    return MatchResult(
        rank=track.rank,
        title=track.title,
        artist=track.artist,
        album=track.album,
        service=track.service,
        **localized,
        song_id=track.song_id,
        album_id=track.album_id,
        artwork_url=track.artwork_url,
        video_id=prev["video_id"],
        yt_title=prev.get("yt_title", ""),
        yt_artist=prev.get("yt_artist", ""),
        yt_album=prev.get("yt_album", ""),
        score=prev.get("score", 0.0),
        title_score=prev.get("title_score", 0.0),
        artist_score=prev.get("artist_score", 0.0),
        album_score=prev.get("album_score", 0.0),
        yt_result_type=prev.get("yt_result_type", "song"),
        query=prev.get("query", status),
        status=status,
    )


def env_or_arg(value: str | None, env_name: str, *, required: bool = True) -> str:
    resolved = value or os.environ.get(env_name, "")
    if required and not resolved:
        raise SystemExit(f"Missing required value: --{env_name.lower().replace('_', '-')} or {env_name}")
    return resolved


def unique_values(values: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        cleaned = value.strip()
        if not cleaned:
            continue
        key = normalize_text(cleaned)
        if key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
    return unique


@lru_cache(maxsize=1024)
def split_artist_names(value: str) -> list[str]:
    parts = re.split(r"\s*(?:,|&| and | x | X | with |\+)\s*|\s+(?:및|와|과)\s+", value)
    return [part.strip() for part in parts if part.strip()]


@lru_cache(maxsize=1024)
def _feature_credits(title: str) -> tuple[str, list[tuple[str, str]]]:
    title = artist_name_key(title or "")
    marker = re.search(r"(?:(?P<bracket>[(\[])\s*(?:feat(?:uring)?|ft|with)|\s+(?:feat(?:uring)?|ft))(?:\.\s*|\s+)", title)
    if not marker:
        return "", []
    main, guests = title[:marker.start()], title[marker.end():]
    if marker["bracket"]:
        closing = ")" if marker["bracket"] == "(" else "]"
        guests, end, suffix = guests.partition(closing)
        if not end or re.search(r"[()\[\]]", guests):
            return "", []
        main += suffix
    else:
        # A trailing edition or subtitle is part of the recording title.
        suffix = re.search(r"\s+[-–—|]\s+|\s*[(\[]", guests)
        if suffix:
            main += guests[suffix.start():]
            guests = guests[:suffix.start()]
    credits = []
    for guest in split_artist_names(guests.replace(";", ",")):
        name, _, group = guest.partition(" of ")
        credits.append((name, group))
    return artist_name_key(main), sorted(credits)


def _matching_feature_affiliation(left: str, right: str) -> bool:
    left_title, left_credits = _feature_credits(left)
    right_title, right_credits = _feature_credits(right)
    if not left_title or left_title != right_title or left_credits == right_credits:
        return False
    return len(left_credits) == len(right_credits) and all(
        name == other and (not group or not other_group or group == other_group)
        for (name, group), (other, other_group) in zip(left_credits, right_credits)
    )


@lru_cache(maxsize=1024)
def _extract_parentheses_variants(value: str, *, for_title: bool = False) -> list[str]:
    if not value:
        return []
    variants = [value]
    # 괄호나 구분자(/, |)를 기준으로 원곡명과 부제목을 분리하여 변형 생성
    match = re.search(r"^(.*?)\s*[\(\[/\uFF08]\s*(.*?)\s*[\)\]/\uFF09]\s*$", value)
    if match:
        main, sub = match.groups()
        if main:
            variants.append(main.strip())
        # A release year is not an alternate title. Keep actual titles like "2022".
        year_suffix = (
            for_title and main and value.rstrip().endswith((")", "]", "）"))
            and re.fullmatch(r"(?:19|20)\d{2}", unicodedata.normalize("NFKC", sub))
        )
        if sub and not year_suffix:
            variants.append(sub.strip())

    # Try splitting by common delimiters if no parentheses match
    if len(variants) == 1:
        for delim in [" / ", " | ", " - "]:
            if delim in value:
                parts = value.split(delim)
                variants.extend([p.strip() for p in parts if p.strip()])
                break
    return variants


def _normalize_cached_names(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(item) for item in parsed if str(item)]
        except json.JSONDecodeError:
            pass
    return []


_SONG_FIELDS = ("title_ko", "title_en", "artist_ko", "artist_en", "album_ko", "album_en")


def _normalize_cached_song(row) -> dict[str, str]:
    return {field: row.get(field) or "" for field in _SONG_FIELDS}


class BilingualCache:
    """Buffer Aiven translations until the worker finishes."""

    def __init__(self):
        self.read_only = False
        self.loaded = False
        self.load_error: Exception | None = None
        self.artists: dict[str, list[str]] = {}
        self.songs: dict[str, dict[str, str]] = {}
        self.dirty_artists: dict[str, tuple[list[str], str]] = {}
        self.dirty_songs: dict[str, tuple[dict[str, str], str]] = {}

    def _ensure_loaded(self):
        if self.loaded:
            return
        try:
            with (closing(hype_db_schema._open_connection()) as conn,
                  conn.cursor(cursor_factory=DictCursor) as cursor):
                cursor.execute("SELECT artist_id, names FROM ytmusic_artist_translations")
                artists = {
                    artist_id: names
                    for artist_id, raw_names in cursor
                    if (names := _normalize_cached_names(raw_names))
                }
                cursor.execute("""
                    SELECT video_id, title_ko, title_en, artist_ko, artist_en, album_ko, album_en
                    FROM ytmusic_song_translations
                """)
                songs = {row["video_id"]: _normalize_cached_song(row) for row in cursor}
        except Exception as exc:
            self.load_error = exc
            raise RuntimeError("Aiven bilingual cache could not be loaded") from exc
        self.artists, self.songs = artists, songs
        self.loaded = True
        self.load_error = None
        LOG.info("Loaded YTMusic bilingual cache from PostgreSQL: %d artists, %d songs", len(artists), len(songs))

    def get_artist(self, artist_id: str) -> list[str] | None:
        if not self.read_only:
            self._ensure_loaded()
        return self.artists.get(artist_id)

    def set_artist(self, artist_id: str, names: list[str]):
        if self.read_only:
            return
        self._ensure_loaded()
        now_str = datetime.now(timezone.utc).isoformat()
        self.artists[artist_id] = names
        self.dirty_artists[artist_id] = (names, now_str)

    def get_song(self, video_id: str) -> dict[str, str] | None:
        if not self.read_only:
            self._ensure_loaded()
        return self.songs.get(video_id)

    def set_song(self, video_id: str, details: dict[str, str]):
        if self.read_only:
            return
        self._ensure_loaded()
        now_str = datetime.now(timezone.utc).isoformat()
        normalized = _normalize_cached_song(details)
        self.songs[video_id] = normalized
        self.dirty_songs[video_id] = (normalized, now_str)

    def flush(self):
        if self.read_only:
            return
        if self.load_error is not None:
            # Matching callers may catch lookup errors; saving must still fail.
            raise RuntimeError("Aiven bilingual cache could not be loaded") from self.load_error
        if not (self.dirty_artists or self.dirty_songs):
            return
        conn = None
        try:
            conn = hype_db_schema._open_connection()
            with conn.cursor() as cursor:
                if self.dirty_artists:
                    artist_rows = [
                        (artist_id, Json(names), updated_at)
                        for artist_id, (names, updated_at) in self.dirty_artists.items()
                    ]
                    execute_values(
                        cursor,
                        """
                        INSERT INTO ytmusic_artist_translations (artist_id, names, updated_at)
                        VALUES %s
                        ON CONFLICT (artist_id) DO UPDATE SET
                            names = EXCLUDED.names,
                            updated_at = EXCLUDED.updated_at
                        """,
                        artist_rows,
                    )
                if self.dirty_songs:
                    song_rows = [
                        (video_id, *(details.get(field, "") for field in _SONG_FIELDS), updated_at)
                        for video_id, (details, updated_at) in self.dirty_songs.items()
                    ]
                    execute_values(
                        cursor,
                        """
                        INSERT INTO ytmusic_song_translations (
                            video_id, title_ko, title_en, artist_ko, artist_en, album_ko, album_en, updated_at
                        )
                        VALUES %s
                        ON CONFLICT (video_id) DO UPDATE SET
                            title_ko = EXCLUDED.title_ko,
                            title_en = EXCLUDED.title_en,
                            artist_ko = EXCLUDED.artist_ko,
                            artist_en = EXCLUDED.artist_en,
                            album_ko = EXCLUDED.album_ko,
                            album_en = EXCLUDED.album_en,
                            updated_at = EXCLUDED.updated_at
                        """,
                        song_rows,
                    )
            conn.commit()
            LOG.info(
                "Flushed YTMusic bilingual cache to PostgreSQL: %d artists, %d songs",
                len(self.dirty_artists),
                len(self.dirty_songs),
            )
            self.dirty_artists.clear()
            self.dirty_songs.clear()
        except Exception as exc:
            if conn is not None:
                conn.rollback()
            raise RuntimeError("Aiven bilingual cache could not be saved") from exc
        finally:
            if conn is not None:
                conn.close()


BILINGUAL_CACHE = BilingualCache()
atexit.register(BILINGUAL_CACHE.flush)


@contextmanager
def bilingual_cache_read_only():
    """Prevent a dry run from opening or writing the persistent bilingual cache."""
    previous = BILINGUAL_CACHE.read_only
    BILINGUAL_CACHE.read_only = True
    try:
        yield
    finally:
        BILINGUAL_CACHE.read_only = previous


def resolve_bilingual_artist(yt_ko: YTMusic, artist_id: str) -> list[str]:
    cached = BILINGUAL_CACHE.get_artist(artist_id)
    if cached is not None:
        return cached

    names = []
    for locale in ("ko", "en"):
        try:
            client = yt_ko if locale == "ko" else get_ytmusic_en(yt_ko)
            name = _artist_name_for_metadata(client, artist_id)
            if name:
                names.append(name)
                names.extend(_extract_parentheses_variants(name))
        except Exception as exc:
            LOG.debug("Failed to get %s artist for %s: %s", locale.upper(), artist_id, exc)

    unique_names = unique_values(names)
    if unique_names:
        BILINGUAL_CACHE.set_artist(artist_id, unique_names)
    return unique_names


def _artist_name_for_metadata(client: YTMusic, artist_id: str) -> str | None:
    try:
        artist = _read_metadata_with_retry(client.get_artist, artist_id)
        name = artist.get("name") if isinstance(artist, dict) else None
    except KeyError:
        # Topic channels and empty music tabs break the SDK's full-page parser.
        payload = _read_metadata_with_retry(client._send_request, "browse", {"browseId": artist_id})
        header = payload.get("header") if isinstance(payload, dict) else None
        if not isinstance(header, dict):
            raise
        visual = header.get("musicVisualHeaderRenderer")
        profile = visual if visual is not None else header.get("musicImmersiveHeaderRenderer")
        if not isinstance(profile, dict):
            raise
        if visual is not None:
            channel = profile.get("subscriptionButton", {}).get("subscribeButtonRenderer", {}).get("channelId")
            if channel != artist_id:
                raise ValueError("Topic channel header does not identify the requested artist ID")
        title = profile.get("title") or {}
        runs = title.get("runs")
        name = "".join(row["text"] for row in runs) if (
            isinstance(runs, list) and runs and all(isinstance(row, dict) and isinstance(row.get("text"), str) for row in runs)
        ) else title.get("simpleText")
        if visual is not None and isinstance(name, str):
            name = re.sub(r"\s+-\s+(?:Topic|주제)\s*$", "", name, flags=re.IGNORECASE)
    return name.strip() if isinstance(name, str) and name.strip() else None


def _watch_playlist_for_metadata(client: YTMusic, video_id: str) -> dict[str, Any]:
    try:
        return _read_metadata_with_retry(client.get_watch_playlist, videoId=video_id)
    except KeyError as exc:
        if exc.args not in (("endpoint",), ("videoId",)):
            raise
        from ytmusicapi.parsers.watch import parse_watch_playlist, parse_watch_track

        payload = _read_metadata_with_retry(client._send_request, "next", {
            "videoId": video_id, "playlistId": "RDAMVM" + video_id,
            "enablePersistentPlaylistPanel": True, "isAudioOnly": True,
            "tunerSettingValue": "AUTOMIX_SETTING_NORMAL",
            "watchEndpointMusicSupportedConfigs": {"watchEndpointMusicConfig": {
                "hasPersistentPlaylistPanel": True, "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
            }},
        })
        tabs = payload["contents"]["singleColumnMusicWatchNextResultsRenderer"]["tabbedRenderer"]["watchNextTabbedResultsRenderer"]["tabs"]
        queue = tabs[0]["tabRenderer"]["content"]["musicQueueRenderer"]["content"]["playlistPanelRenderer"]
        rows = queue["contents"]
        if exc.args == ("endpoint",):
            # The optional related/lyrics tab is missing; the queue may still parse normally.
            try:
                return {"tracks": parse_watch_playlist(rows)}
            except KeyError as queue_error:
                if queue_error.args != ("videoId",):
                    raise

        # A recommendation or video counterpart can lack videoId even when the requested track is intact.
        targets = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            wrapper = row.get("playlistPanelVideoWrapperRenderer")
            primary = wrapper.get("primaryRenderer") if isinstance(wrapper, dict) else row
            track = primary.get("playlistPanelVideoRenderer") if isinstance(primary, dict) else None
            if isinstance(track, dict) and track.get("videoId") == video_id:
                targets.append(track)
        if len(targets) != 1 or "unplayableText" in targets[0]:
            raise RuntimeError(f"Cannot verify a unique available watch track for {video_id}") from exc
        verified_row = parse_watch_track(targets[0])
        LOG.info("Read the exact watch track for %s after a missing videoId", video_id)
        return {"tracks": [verified_row]}


def resolve_bilingual_song(yt_ko: YTMusic, video_id: str) -> dict[str, str]:
    cached = BILINGUAL_CACHE.get_song(video_id)
    if cached is not None:
        return cached

    details = dict.fromkeys(_SONG_FIELDS, "")
    for locale in ("ko", "en"):
        try:
            client = yt_ko if locale == "ko" else get_ytmusic_en(yt_ko)
            payload = _watch_playlist_for_metadata(client, video_id)
            tracks = payload.get("tracks") if isinstance(payload, dict) else None
            if not isinstance(tracks, list):
                continue
            track = next((t for t in tracks if isinstance(t, dict) and t.get("videoId") == video_id), None)
            if not track:
                LOG.debug("%s watch playlist did not contain requested video %s", locale.upper(), video_id)
                continue
            details[f"title_{locale}"] = track.get("title", "")
            details[f"artist_{locale}"] = ", ".join(
                a["name"] for a in track.get("artists", []) if a.get("name") and a.get("id") is not None
            )
            details[f"album_{locale}"] = (track.get("album") or {}).get("name", "")
        except Exception as exc:
            LOG.debug("Failed to get %s song details for %s: %s", locale.upper(), video_id, exc)

    if details["title_ko"] or details["title_en"]:
        BILINGUAL_CACHE.set_song(video_id, details)
    return details


def artist_variants(artist: str) -> list[str]:
    # 1. Start with the direct name and its aliases
    base_variants = ALIASES.get_variants(artist, "artist")

    # 2. Add split artist parts (e.g. "A & B" -> ["A", "B"]) and their aliases
    expanded = []
    for v in base_variants:
        expanded.extend(_extract_parentheses_variants(v))
        parts = split_artist_names(v)
        for part in parts:
            expanded.extend(_extract_parentheses_variants(part))
            expanded.append(part)

    return unique_values(expanded)


def _text_variants(text, category):
    return unique_values([part for alias in ALIASES.get_variants(text, category)
                          for part in _extract_parentheses_variants(alias, for_title=category == "title")])


def title_variants(title: str) -> list[str]:
    return _text_variants(title, "title")


def album_variants(album: str) -> list[str]:
    return _text_variants(album, "album") if album else []


def similarity(left: str, right: str, is_title: bool = False) -> float:
    """
    두 텍스트 간의 유사도를 측정합니다.
    - 부분 일치(Subset matching) 감지: "Song (English Ver.)"과 "Song" 매칭 시 0.95 부여
    - CJK 문자 특화: 한국어/일본어 등은 짧은 단어라도 정보량이 많으므로 더 낮은 길이 임계값 적용
    - 토큰 기반 및 서퀀스 기반 유사도 결합
    """
    if is_title:
        left = strip_content_rating_version_markers(left)
        right = strip_content_rating_version_markers(right)
    left_norm = normalize_text(left)
    right_norm = normalize_text(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        if is_title:
            def extract_feat(text: str) -> str:
                # Match (feat. X) or [feat. X]
                match = re.search(r"\((?:feat\.?|ft\.?)\s*([^)]+)\)", text, re.IGNORECASE)
                if not match:
                    match = re.search(r"\[(?:feat\.?|ft\.?)\s*([^\]]+)\]", text, re.IGNORECASE)
                if not match:
                    match = re.search(r"\b(?:feat\.?|ft\.?)\s*(.+)$", text, re.IGNORECASE)
                return normalize_text(match.group(1)) if match else ""

            feat_l = extract_feat(left)
            feat_r = extract_feat(right)
            if feat_l != feat_r:
                # Mismatch in featuring artist: apply penalty (0.85 instead of 1.0)
                return 0.85
        return 1.0

    # 1-2 digit number mismatch check (e.g. "Part 1" vs "Part 2", "Untitled 08" vs "Untitled 07")
    left_digits = {str(int(d)) for d in re.findall(r'(?<!\d)\d{1,2}(?!\d)', left_norm)}
    right_digits = {str(int(d)) for d in re.findall(r'(?<!\d)\d{1,2}(?!\d)', right_norm)}
    if left_digits and right_digits and not left_digits.intersection(right_digits):
        return 0.0

    if is_title and left_norm in right_norm:
        if right_norm.startswith(left_norm):
            remaining = right_norm[len(left_norm):].strip()
            # Don't treat as subset match if remaining contains a version/variant specifier.
            # e.g. source='BOOMPALA', candidate='BOOMPALA (KIM CHAEWON ver.)' → different recording.
            _is_variant_suffix = bool(re.search(
                r"\b(ver\.?|version|edition|remix|inst\.?|instrumental|cover|arrange|feat\.?|ft\.?)\b",
                remaining, re.IGNORECASE,
            ))
            if not remaining or (
                not _is_variant_suffix
                and all(ord(c) < 128 or c.isspace() for c in remaining)
            ):
                return 0.95


    from collections import Counter
    left_counts = Counter(left_norm.split())
    right_counts = Counter(right_norm.split())
    if left_counts and right_counts:
        intersection_counts = left_counts & right_counts
        intersection_len = sum(intersection_counts.values())
        left_len = sum(left_counts.values())
        right_len = sum(right_counts.values())
        containment = intersection_len / left_len
        coverage = intersection_len / right_len
        token_score = (containment * 0.8) + (coverage * 0.2)
    else:
        token_score = 0.0

    seq_score = SequenceMatcher(None, left_norm, right_norm).ratio()

    l_no_space, r_no_space = left_norm.replace(" ", ""), right_norm.replace(" ", "")
    no_space_score = 1.0 if l_no_space == r_no_space and l_no_space else 0.0

    if left_norm in right_norm or right_norm in left_norm:
        short, long = (left_norm, right_norm) if len(left_norm) < len(right_norm) else (right_norm, left_norm)
        len_ratio = len(short) / len(long)
        is_cjk = any('\u3040' <= c <= '\u30ff' or '\u4e00' <= c <= '\u9fff' or '\uac00' <= c <= '\ud7af' for c in short)
        threshold = 2 if is_cjk else 4

        if len(short) >= threshold:
            if is_cjk:
                substr_score = max(0.85, 0.85 * (len_ratio ** 0.5))
            else:
                substr_score = 0.85 * (len_ratio ** 0.5)
        else:
            substr_score = 0.85 * (len_ratio ** 0.5)
    else:
        substr_score = 0.0

    return max(token_score, seq_score, substr_score, no_space_score)


def duration_to_seconds(value: str | None) -> int:
    if not value:
        return 0
    total = 0
    for part in str(value).split(":"):
        if not part.isdigit():
            return 0
        total = total * 60 + int(part)
    return total


def ytmusic_url(video_id: str | None) -> str:
    return f"https://music.youtube.com/watch?v={video_id}" if video_id else ""


def normalize_video_title(title: str | None) -> str:
    value = re.sub(
        r"\b(official|mv|m/v|music video|live|stage|performance|lyrics?)\b",
        " ",
        title or "",
        flags=re.IGNORECASE,
    )
    value = re.sub(r"\[[^\]]+\]|\([^)]+\)", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def ytmusic_result_type(value: str | None) -> str:
    value = (value or "").strip().lower()
    if value in {"song", "노래"}:
        return "song"
    if value in {"video", "동영상"}:
        return "video"
    return value


def resolve_video_to_song(
    ytmusic: YTMusic,
    *,
    video_id: str,
    title: str,
    artist: str = "",
    duration_seconds: int = 0,
    threshold: float = 0.86,
    search_limit: int = 10,
) -> dict[str, Any]:
    normalized_title = normalize_video_title(title)
    if not normalized_title:
        return {
            "resolved_video_id": video_id,
            "resolved_title": title,
            "resolved_artist": artist,
            "resolved_album": "",
            "mapping_status": "kept_original_video",
            "mapping_reason": "empty_normalized_title",
            "mapping_score": 1.0,
        }
    query = f"{normalized_title} {artist or ''}".strip()
    candidates = search_ytmusic_songs(ytmusic, query, search_limit, track_title=normalized_title, track_artist=artist)
    best = None
    best_score = 0.0
    best_threshold = threshold
    for index, result in enumerate(candidates):
        name, credit = result.get("title", ""), result_artists(result)
        original_score = similarity(artist, credit)
        titles = [name]
        artist_score = original_score
        if result.get("videoId") and (index < 2 or original_score >= 0.7):
            try:
                details = resolve_bilingual_song(ytmusic, result["videoId"])
                titles.extend(t for t in (details.get("title_ko"), details.get("title_en")) if t)
                artists = [a for a in (details.get("artist_ko"), details.get("artist_en")) if a]
                artist_score = max(original_score, _best_similarity([artist], artists))
            except Exception as exc:
                LOG.debug("Using search metadata for %s: %s", result["videoId"], exc)

        if _has_recording_version_mismatch([title, normalized_title], titles):
            LOG.debug("Rejected video-to-song version mismatch: source=%s candidate=%s", [title, normalized_title], titles)
            continue
        title_score = _best_similarity([normalized_title], titles, is_title=True)
        score = title_score * 0.7 + (artist_score * 0.3 if artist else 0.3)
        kind = ytmusic_result_type(result.get("resultType"))
        if kind == "song":
            score += 0.05
        elif kind == "video":
            score -= 0.15
        text = f"{name or ''} {result_album(result) or ''} {credit or ''}".lower()
        if re.search(r"\b(live|mv|m/v|music video|performance|stage|clip|shorts?|broadcast)\b", text):
            score -= 0.25

        if score > best_score:
            best, best_score = result, score
            # Only the artist credit in the search result can lower the acceptance threshold.
            best_threshold = min(threshold, 0.75) if kind == "song" and original_score >= 0.8 else threshold

    if best and best.get("videoId") and best_score >= best_threshold:
        status = "already_song" if best["videoId"] == video_id else "resolved_to_song"
        video_id, title, artist = best["videoId"], best.get("title", ""), result_artists(best)
    else:
        status = "kept_original_video" if best_score else "failed"
    return {
        "resolved_video_id": video_id, "resolved_title": title, "resolved_artist": artist,
        "resolved_album": result_album(best) if best else "",
        "mapping_status": status, "mapping_reason": query, "mapping_score": round(best_score, 3),
    }


def result_artists(result: dict[str, Any]) -> str:
    """유튜브 검색 결과에서 아티스트 명칭을 추출합니다."""
    artists = result.get("artists")
    if artists:
        return " ".join(a.get("name", "") for a in artists)

    # Fallback to 'author' or 'podcast' for videos/episodes
    author = result.get("author")
    if author:
        return author if isinstance(author, str) else author.get("name", "")

    podcast = result.get("podcast")
    if podcast:
        return podcast.get("name", "")

    return ""


def result_album(result: dict[str, Any]) -> str:
    album = result.get("album")
    if album:
        return album if isinstance(album, str) else album.get("name", "")

    # Check 'playlist' field (used for some result types)
    playlist = result.get("playlist")
    if playlist:
        return playlist.get("name", "")

    return ""


def is_song_result(result: dict[str, Any]) -> bool:
    # Strictly allow only songs and videos. Episodes (TV clips) are forbidden.
    allowed_types = ["song", "video", "노래", "동영상"]
    return result.get("resultType") in allowed_types and bool(result.get("videoId"))


def _has_recording_version_mismatch(
    target_titles: list[str],
    candidate_titles: list[str],
) -> bool:
    target_titles = [title for title in target_titles if title]
    candidate_titles = [title for title in candidate_titles if title]
    if not target_titles or not candidate_titles:
        return False

    target_has_version = any(version_signature(title) for title in target_titles)
    candidate_has_version = any(version_signature(title) for title in candidate_titles)
    if not target_has_version and not candidate_has_version:
        return False

    return all(
        has_version_mismatch(target_title, candidate_title)
        for target_title in target_titles
        for candidate_title in candidate_titles
    )


def _best_similarity(targets, candidates, *, is_title=False):
    return max((similarity(t, c, is_title=is_title) for t in targets for c in candidates), default=0.0)


def _artist_variants(names):
    return unique_values([v for name in names for v in artist_variants(name)])


def _album_score(source_albums, candidate_albums, titles):
    # Localized albums compare within the same language. The raw album is tried in both.
    score = 0.0
    for variants, album in zip(source_albums, candidate_albums):
        if album:
            score = max(score, _best_similarity(variants, [album]))
            if normalize_text(album) in titles:
                score = max(score, 0.9)
    return score


def _channel_names(ytmusic, artist_id):
    try:
        return resolve_bilingual_artist(ytmusic, artist_id)
    except Exception as exc:
        LOG.debug("Failed to resolve bilingual artist %s: %s", artist_id, exc)
        return []


def _version_penalty(sources, title, album, details):
    source = " ".join(f"{t.title} {t.artist} {t.album}" for t in sources)
    fields = (title, album, details.get("title_ko", ""), details.get("title_en", ""))
    source = normalize_edition_labels(source.lower())
    candidate = normalize_edition_labels(" ".join(fields).lower())
    if re.search(r"\blive\b", candidate):
        def has_live(values):
            return any("live" in version_signature(value).split("|") for value in values)

        if has_live(fields) and not has_live(v for t in sources for v in (t.title, t.album)):
            return 0.5

    # First unmatched marker wins. A performance label precedes cover/language labels.
    for penalty, markers in (
        (0.5, ("preview", "teaser", "instrumental", "inst", "karaoke", "performance",
               "acoustic", "sped up", "slowed", "remix", "clip", "broadcast")),
        (0.1, ("cover", "커버", "tribute", "fanmade", "mashup",
               "japanese", "japanese ver", "japanese version", "jp ver", "jp version",
               "chinese", "chinese ver", "chinese version", "cn ver", "cn version",
               "english ver", "english version", "eng ver", "eng version")),
    ):
        for marker in markers:
            pattern = rf"\b{re.escape(marker)}\b" if marker.isascii() else marker
            if re.search(pattern, candidate) and not re.search(pattern, source):
                return penalty
    return 1.0


def _source_artist_groups(text):
    groups = []
    for part in unique_values(split_artist_names(text)):
        group = {normalize_text(name)
                 for alias in ALIASES.get_variants(part, "artist")
                 for name in _extract_parentheses_variants(alias) if name}
        if group:
            groups.append(group)
    return groups


def _candidate_artist_groups(artists, localized, fallback, ytmusic):
    def noise(name):
        return any(word in name for word in ("조회수", "views", "topic", "주제"))

    groups, seen = [], set()
    for artist in artists:
        name, channel = artist.get("name"), artist.get("id")
        if not name or noise(normalize_text(name)):
            continue
        names = [name]
        if channel and channel not in seen and ytmusic:
            seen.add(channel)
            names.extend(_channel_names(ytmusic, channel))
        groups.append({normalize_text(n) for n in names if n})
    if groups:
        return groups
    parts = [part for name in localized for part in split_artist_names(name)]
    if not parts and fallback:
        parts = split_artist_names(fallback)
    return [{key} for part in unique_values(parts) if (key := normalize_text(part)) and not noise(key)]


def _credit_score(score, views, candidates):
    # EN and KO are alternative credits. Either view can explain an extra singer.
    if not views or not candidates:
        return score

    def matches(left, right):
        return any(similarity(a, b) >= 0.85 for a in left for b in right)

    def coverage(view):
        return sum(any(matches(group, c) for c in candidates) for group in view) / len(view)

    best = max(coverage(view) for view in views)
    if best < 1.0:
        score *= 1.0 - 0.5 * (1.0 - best)
    if any(not any(matches(group, c) for view in views for group in view) for c in candidates):
        score *= 0.70
    return score


def _unmatched_feature(sources, titles, artists):
    for title in titles:
        if any(_matching_feature_affiliation(track.title, title) for track in sources):
            continue
        for credit in re.findall(r"\b(?:with|feat\.?|ft\.?|featuring)\b\s*([a-zA-Z0-9가-힣\s]+)", title, re.I):
            name = credit.strip()
            if len(name) < 2 or any(similarity(a, name) >= 0.85 for a in artists):
                continue
            text = " ".join(f"{t.title} {t.album}" for t in sources)
            if normalize_text(name) not in normalize_text(text.lower()):
                return True
    return False


def score_result(
    track_en: SourceTrack,
    result: dict[str, Any],
    track_ko: SourceTrack | None = None,
    ytmusic: YTMusic | None = None,
    *,
    force_resolve: bool = False,
    require_verified_artist: bool = False,
    localized_metadata: dict[str, str] | None = None,
) -> tuple[float, float, float, float]:
    yt_title = result.get("title", "")
    yt_album = result_album(result)
    yt_artists = result_artists(result)
    video_id = result.get("videoId")
    artists = result.get("artists") or []
    sources = [track_en, track_ko] if track_ko else [track_en]
    source_titles = [track_en.title] + ([track_ko.title] if track_ko and track_ko.title else [])
    source_artists = [t.artist for t in sources if t.artist]
    target_titles = unique_values([v for title in source_titles for v in title_variants(title)])
    target_artists = _artist_variants(source_artists)
    normalized_titles = {normalize_text(title) for title in target_titles}
    source_albums = (album_variants(track_en.album), album_variants(track_ko.album) if track_ko else [])
    has_album = any(t.album for t in sources)

    def title_score_for(titles):
        if any(_matching_feature_affiliation(t, c) for t in source_titles for c in titles):
            return 1.0
        variants = unique_values([v for title in titles for v in title_variants(title)])
        return _best_similarity(target_titles, variants, is_title=True)

    def album_weight(score, found):
        if not has_album:
            return 1.0
        return 0.7 + score * 0.3 if found else 0.9

    # Use only raw evidence to decide whether to fetch bilingual metadata.
    titles = [yt_title]
    names = [a["name"] for a in artists if a.get("name")]
    if not names and yt_artists:
        names.append(yt_artists)
    candidate_artists = _artist_variants(names)
    title_score = title_score_for(titles)
    artist_score = _best_similarity(target_artists, candidate_artists)
    album_score = _album_score(source_albums, (yt_album, yt_album), normalized_titles)
    if title_score >= 0.95 and artist_score >= 0.95:
        if any(normalize_text(v) in normalized_titles for variants in source_albums for v in variants):
            album_score = max(album_score, 0.9)
    multiplier = album_weight(album_score, yt_album)
    raw_score = title_score * artist_score * multiplier
    should_resolve = force_resolve or raw_score >= 0.4 or title_score >= 0.7 or artist_score >= 0.7
    details = {}
    if should_resolve and ytmusic and video_id:
        try:
            details = resolve_bilingual_song(ytmusic, video_id) or {}
        except Exception as exc:
            LOG.debug("Failed to resolve bilingual song details for %s: %s", video_id, exc)
    if localized_metadata is not None:
        localized_metadata.update(details)

    titles.extend(details[k] for k in ("title_ko", "title_en") if details.get(k))
    if _has_recording_version_mismatch(
        [normalize_edition_labels(t) for t in source_titles],
        [normalize_edition_labels(t) for t in titles],
    ):
        LOG.debug("Rejected version mismatch: target=%s candidate=%s", source_titles, titles)
        return 0.0, 0.0, 0.0, album_score

    localized = [details[k] for k in ("artist_ko", "artist_en") if details.get(k)]
    if details:
        title_score = title_score_for(titles)
        names.extend(localized)
        for artist in artists:
            if artist.get("id"):
                names.extend(_channel_names(ytmusic, artist["id"]))
        candidate_artists = _artist_variants(names)
        artist_score = _best_similarity(target_artists, candidate_artists)
        albums = (details.get("album_en"), details.get("album_ko"))
        if any(albums):
            album_score = max(album_score, _album_score(source_albums, albums, normalized_titles))
            multiplier = album_weight(album_score, True)

    if not source_artists:
        return title_score * multiplier, title_score, 0.0, album_score
    group = ALIASES.solo_artist(track_en, track_ko)
    same_solo_artist = group is not None and group.accepts(result, details)
    if require_verified_artist and not same_solo_artist:
        return 0.0, title_score, 0.0, album_score
    if same_solo_artist:
        artist_score = 1.0
    score = title_score * artist_score * multiplier
    score *= _version_penalty(sources, yt_title, yt_album, details)

    if not same_solo_artist and any(len(name.strip()) <= 5 for name in source_artists):
        target = {word for name in target_artists for word in normalize_text(name).split()}
        candidate = {word for name in candidate_artists for word in normalize_text(name).split()}
        if target and candidate and target.isdisjoint(candidate):
            score *= 0.1

    views = [groups for name in source_artists if (groups := _source_artist_groups(name))]
    candidates = _candidate_artist_groups(artists, localized, yt_artists, ytmusic)
    if not same_solo_artist:
        score = _credit_score(score, views, candidates)
    if _unmatched_feature(sources, titles, target_artists):
        score *= 0.5
    if result.get("resultType") in ("video", "동영상"):
        score *= 0.90
    return score, title_score, artist_score, album_score


def passes_match_gates(
    track: SourceTrack,
    *,
    score: float,
    title_score: float,
    artist_score: float,
    min_score: float,
    min_title_score: float,
    min_artist_score: float,
) -> bool:
    if score < min_score or title_score < min_title_score:
        return False
    if track.artist and artist_score < min_artist_score:
        return False
    return True


def search_queries_for_track(track: SourceTrack, track_ko: SourceTrack | None) -> list[str]:
    queries, titles, artists = [], [], []
    for source in (track, track_ko):
        if not source:
            continue
        title = (source.title or "").strip()
        artist = (source.artist or "").strip()
        if title:
            titles.append(title)
        if artist:
            artists.append(artist)
        if title and artist:
            base = f"{title} {artist}"
            queries.append(base)
            album = re.sub(r"\s*-\s*(EP|Single)\b.*$", "", (source.album or "").strip(), flags=re.I).strip()
            if album:
                queries.append(f"{base} {album}")

    title_names = unique_values([name for title in titles for name in title_variants(title)])
    artist_names = _artist_variants(artists)
    queries.extend(f"{title} {artist}" for title in title_names[:2] for artist in artist_names[:2])
    return unique_values(queries + titles)


def _album_artist_credit(result):
    artists = result.get("artists")
    if isinstance(artists, list):
        return " ".join(a.get("name", "") for a in artists)
    if isinstance(artists, str):
        return artists
    artist = result.get("artist")
    if isinstance(artist, dict):
        return artist.get("name", "")
    return artist if isinstance(artist, str) else ""


def _mixed_search_candidates(ytmusic, results, *, artists, album_titles, song_titles):
    """Look up matching albums only. Their tracks precede direct hits in the final pool."""
    tracks, direct = [], []
    for result in results:
        kind = ytmusic_result_type(result.get("resultType"))
        if kind in {"song", "video"} and result.get("videoId"):
            direct.append(result)
            continue
        album_id = result.get("browseId")
        if kind != "album" or not album_id:
            continue

        credit = _album_artist_credit(result)
        if not any(similarity(name, credit) >= 0.7 for name in artists if name):
            continue
        album_title = normalize_text(result.get("title", ""))
        if not any(normalize_text(title) == album_title for title in album_titles if title):
            continue

        try:
            album = ytmusic.get_album(album_id)
            for track in album.get("tracks", []):
                title = track.get("title", "")
                if not track.get("videoId") or not any(
                    similarity(name, title, is_title=True) >= 0.85 or _matching_feature_affiliation(name, title)
                    for name in song_titles if name
                ):
                    continue
                tracks.append({
                    "resultType": "song", "videoId": track["videoId"], "title": title,
                    "artists": album.get("artists"), "album_track_credits": track.get("artists"),
                    "album": {"name": album.get("title"), "id": album_id},
                    "duration": track.get("duration"), "duration_seconds": track.get("duration_seconds"),
                })
        except Exception as exc:
            LOG.warning("Failed to resolve tracks from album %s: %s", album_id, exc)
    return tracks + direct


def _merge_search_candidates(mixed, songs, limit, source_has_guests):
    """Each stage can add up to limit distinct IDs and enrich previously seen IDs."""
    pool = {}
    for stage in (mixed, songs):
        capacity = len(pool) + limit
        for candidate in stage:
            video_id = candidate["videoId"]
            if video_id not in pool and len(pool) >= capacity:
                continue
            views = pool.setdefault(video_id, {})
            title = candidate.get("title") or ""
            credit = artist_name_key(title) if source_has_guests and _feature_credits(title)[1] else ""
            existing = views.get(credit)
            if existing is None or _candidate_metadata_quality(candidate) > _candidate_metadata_quality(existing):
                views[credit] = candidate

    # Alternate credits must not displace another ID from the top-three lookup.
    primary, alternate = [], []
    for views in pool.values():
        first, *others = views.values()
        primary.append(first)
        alternate.extend(others)
    return primary + alternate


def search_ytmusic_songs(
    ytmusic: YTMusic,
    query: str,
    limit: int,
    *,
    track_title: str = "",
    track_artist: str = "",
    track_album: str = "",
    track_title_ko: str = "",
    track_artist_ko: str = "",
    track_album_ko: str = "",
    min_score: float = 0.6,
    min_title_score: float = 0.65,
    min_artist_score: float = 0.55,
    source_track: SourceTrack | None = None,
    require_verified_artist: bool = False,
) -> list[dict[str, Any]]:
    track = source_track or SourceTrack(1, track_title, track_artist, album=track_album)
    local = None
    if track_title_ko or track_artist_ko:
        local = SourceTrack(1, track_title_ko, track_artist_ko, album=track_album_ko)
    language = source_recording_language(track, local) if source_track else None
    titles = (track.title, track_title_ko)
    has_guests = any(_feature_credits(title)[1] for title in titles)

    def search_stage(stage, **filters):
        try:
            return ytmusic.search(query, **filters, limit=limit), None
        except Exception as exc:
            LOG.warning("Stage %d search failed for query '%s': %s", stage, query, exc)
            return [], exc

    def song_search_sufficient(result):
        localized = {}
        try:
            score, title_score, artist_score, _ = score_result(
                track, result, local, ytmusic=ytmusic, require_verified_artist=require_verified_artist,
                localized_metadata=localized,
            )
            if passes_match_gates(track, score=score, title_score=title_score, artist_score=artist_score,
                                  min_score=max(0.75, min_score), min_title_score=min_title_score,
                                  min_artist_score=min_artist_score):
                return True
            # An edition clash needs one localized song lookup instead of a mixed search.
            if language:
                candidate = _candidate_recording_language(result, localized)
                return language.shares_title(candidate) and language.conflicts_with(candidate)
        except Exception as exc:
            LOG.debug("Error scoring in search_ytmusic_songs: %s", exc)
        return False

    for attempt in range(3):
        try:
            rows, song_error = search_stage(1, filter="songs")
            songs = [row for row in rows[:limit]
                     if ytmusic_result_type(row.get("resultType")) == "song" and row.get("videoId")]
            mixed = []
            if not any(song_search_sufficient(row) for row in songs[:3]):
                rows, mixed_error = search_stage(2)
                if song_error is not None and mixed_error is not None:
                    raise RuntimeError("Both YouTube Music search stages failed") from mixed_error
                mixed = _mixed_search_candidates(
                    ytmusic, rows[:limit], artists=(track_artist, track_artist_ko), song_titles=titles,
                    album_titles=(track_album, track_album_ko, track_title, track_title_ko),
                )
            return _merge_search_candidates(mixed, songs, limit, has_guests)
        except Exception as exc:
            if attempt == 2:
                LOG.error("All search attempts failed for query '%s': %s", query, exc)
                raise RuntimeError(f"YouTube Music search unavailable for {query!r}") from exc
            delay = 3.0 * (attempt + 1)
            LOG.warning("Search failed for query '%s' on attempt %d: %s. Retrying in %.1fs...",
                        query, attempt + 1, exc, delay)
            time.sleep(delay)


def _candidate_metadata_quality(result: dict[str, Any]) -> tuple[int, int, int, int, int]:
    """Prefer complete records for the same video without merging conflicts."""
    has_title = bool(result.get("title"))
    has_artists = bool(result_artists(result))
    has_album = bool(result_album(result))
    has_duration = bool(result.get("duration") or result.get("duration_seconds"))
    is_song = ytmusic_result_type(result.get("resultType")) == "song"
    return (
        sum((has_title, has_artists, has_album, has_duration)),
        int(has_album),
        int(has_artists),
        int(is_song),
        int(has_duration),
    )


def _candidate_metadata_signature(result: dict[str, Any]) -> tuple[str, ...]:
    """Identify an exact metadata view while allowing localized views to be rescored."""
    title = str(result.get("title") or "")
    return (
        str(result.get("videoId") or ""),
        artist_name_key(title) if _feature_credits(title)[1] else normalize_text(title),
        normalize_text(result_artists(result)),
        normalize_text(result_album(result)),
        ytmusic_result_type(result.get("resultType")),
        str(result.get("duration_seconds") or result.get("duration") or ""),
    )


def source_recording_language(track: SourceTrack, track_ko: SourceTrack | None) -> RecordingLanguage:
    views = (track, track_ko) if track_ko else (track,)
    return RecordingLanguage.from_metadata([v.title for v in views], [v.artist for v in views])


def _candidate_recording_language(result, localized) -> RecordingLanguage:
    return RecordingLanguage.from_metadata(
        [result.get("title"), localized.get("title_ko"), localized.get("title_en")],
        [result_artists(result), localized.get("artist_ko"), localized.get("artist_en")],
    )


def _select_language_match(source, passing, evaluated, conflict):
    """Return a passing match, or the recording clues that still need confirmation."""
    best = max(passing, key=lambda item: item["score"], default=None)
    if conflict is None:
        if best is None:
            # Explicit edition mismatches may have already failed the ordinary score gates.
            conflict = next((item["language"] for item in evaluated
                             if source.shares_title(item["language"]) and source.conflicts_with(item["language"])), None)
        else:
            winner = best["language"]
            rivals = any(
                item["result"]["videoId"] != best["result"]["videoId"]
                and winner.artists & item["language"].artists and winner.latin & item["language"].latin
                and winner.different_scripts(item["language"])
                and not (winner.editions or item["language"].editions)
                for item in passing
            )
            if source.conflicts_with(winner) or (rivals and source.artists & winner.artists):
                conflict = winner
        if conflict is None:
            return best, None

    choices = {}
    for item in sorted(passing, key=lambda row: row["score"], reverse=True):
        candidate = item["language"]
        if conflict.latin and candidate.latin and not (conflict.latin & candidate.latin or source.latin & candidate.latin):
            continue
        if not conflict.shares_title(candidate) and not source.shares_title(candidate):
            continue
        supported = source.supports(candidate)
        # An unmarked original can be distinguished from an explicitly labelled edition.
        if conflict.editions and not source.editions and not candidate.editions:
            supported = bool(source.artists & candidate.artists and source.shares_title(candidate)
                             and not source.conflicts_with(candidate))
        if supported:
            choices.setdefault(item["result"]["videoId"], item)
    if len(choices) == 1:
        return next(iter(choices.values())), None
    return None, conflict


def search_youtube_music(
    ytmusic: YTMusic,
    track: SourceTrack,
    track_ko: SourceTrack | None,
    *,
    min_score: float,
    min_title_score: float,
    min_artist_score: float,
    limit: int,
    ignore_video_ids: set[str] | None = None,
    language_conflict: RecordingLanguage | None = None,
) -> MatchResult:
    source = dict(rank=track.rank, title=track.title, artist=track.artist, album=track.album,
                  service=track.service, song_id=track.song_id, album_id=track.album_id,
                  **localized_source_fields(track, track_ko))
    for view in (track, track_ko):
        if not view:
            continue
        key = f"{normalize_text(view.title)}|{normalize_text(view.artist)}"
        video_id = ALIASES.overrides.get(key)
        if video_id:
            LOG.info("Manual override found for '%s | %s' -> video_id: %s", track.title, track.artist, video_id)
            return MatchResult(**source, video_id=video_id, status="manual_override", score=1.0, query="manual_override")

    queries = search_queries_for_track(track, track_ko)
    group = ALIASES.solo_artist(track, track_ko)
    alias_query = None
    if group and len(queries) < 10:
        used = {artist_name_key(query) for query in queries}
        for name in group.names:
            query = f"{track.title} {name}"
            if artist_name_key(query) not in used:
                alias_query = query
                queries = [*queries, query]
                break

    source_language = source_recording_language(track, track_ko)
    local_view = track_ko if track_ko and track_ko.title.strip() else track
    local_query = f"{local_view.title} {local_view.artist}".strip()
    gates = dict(min_score=min_score, min_title_score=min_title_score, min_artist_score=min_artist_score)
    # ignore_video_ids is kept for callers. Playlist deduplication happens after matching.
    evaluated, passing, tried = {}, [], set()
    best = last_search_error = None
    pending = [local_query] if language_conflict else list(queries)
    while pending:
        query = pending.pop(0)
        tried.add(artist_name_key(query))
        verify_artist = query == alias_query
        time.sleep(0.5)
        try:
            if language_conflict:
                results = [row for row in ytmusic.search(query, filter="songs", limit=limit)
                           if ytmusic_result_type(row.get("resultType")) == "song"]
            else:
                results = search_ytmusic_songs(
                    ytmusic, query, limit, track_title=track.title, track_artist=track.artist, track_album=track.album,
                    track_title_ko=track_ko.title if track_ko else "", track_artist_ko=track_ko.artist if track_ko else "",
                    track_album_ko=track_ko.album if track_ko else "", source_track=track,
                    require_verified_artist=verify_artist, **gates,
                )
        except Exception as exc:
            LOG.warning("Search failed: %s (%s)", query, exc)
            last_search_error = exc
            continue

        for index, result in enumerate(results):
            if not is_song_result(result):
                continue
            signature = _candidate_metadata_signature(result)
            if group:
                # A later query may supply a previously missing channel ID.
                signature += ("verified" if group.accepts(result, {}) else "unverified",)
            if signature in evaluated:
                continue

            localized = {}
            score, title_score, artist_score, album_score = score_result(
                track, result, track_ko, ytmusic=ytmusic, force_resolve=index < 3,
                require_verified_artist=verify_artist, localized_metadata=localized,
            )
            if verify_artist and artist_score != 1.0:
                continue
            item = dict(result=result, query=query, language=_candidate_recording_language(result, localized),
                        score=score, title_score=title_score, artist_score=artist_score, album_score=album_score)
            evaluated[signature] = item
            if passes_match_gates(track, score=score, title_score=title_score, artist_score=artist_score, **gates):
                passing.append(item)

        if not evaluated:
            continue
        best, unresolved = _select_language_match(source_language, passing, evaluated.values(), language_conflict)
        if best:
            break
        if unresolved:
            LOG.info("Recording language unresolved for %s (%s)", track.title, query)
            if language_conflict or not local_view.title.strip() or artist_name_key(local_query) in tried:
                break
            language_conflict = unresolved
            pending = [local_query]

    if not best and last_search_error is not None:
        raise RuntimeError(f"YouTube Music search incomplete for {track.title!r}") from last_search_error
    # Preserve the best diagnostic when every candidate fails, without selecting its video.
    selected = best or max(evaluated.values(), key=lambda item: item["score"], default={})
    result = selected.get("result", {})
    return MatchResult(
        **source, status="matched" if best else "failed", video_id=result["videoId"] if best else None,
        artwork_url=track.artwork_url if best else "", query=selected.get("query", ""),
        yt_title=result.get("title", ""), yt_artist=result_artists(result), yt_album=result_album(result),
        yt_result_type=result.get("resultType", ""),
        score=round(selected.get("score", 0.0), 3), title_score=round(selected.get("title_score", 0.0), 3),
        artist_score=round(selected.get("artist_score", 0.0), 3), album_score=round(selected.get("album_score", 0.0), 3),
    )


def chunked(values: list[Any], size: int) -> list[list[Any]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


class StablePlaylistCountMismatch(RuntimeError):
    def __init__(self, message, items, count):
        super().__init__(message)
        self.items = items
        self.count = count


def _playlist_track_count(text):
    match = re.fullmatch(r"(?:노래\s*)?(\d{1,3}(?:,\d{3})+|\d+)\s*(?:tracks?|songs?|곡)", (text or "").strip(), re.I)
    if match:
        return int(match[1].replace(",", ""))


def get_existing_playlist_items(
    ytmusic: YTMusic, playlist_id: str, *, expected_items: list[dict[str, str]] | None = None,
    hidden_items=(), include_unavailable=False, verify_empty=False,
) -> list[dict[str, str]]:
    """Prove complete item ownership; callers still verify song identity separately."""
    expected_items = _audit_playlist_items(expected_items) if expected_items is not None else None
    previous = None
    for attempt in range(3):
        try:
            playlist = ytmusic.get_playlist(playlist_id, limit=None)
        except Exception as exc:
            previous = None
            if isinstance(exc, (IndexError, KeyError)):
                # Immediately after an edit the Music response can lack the shelf.
                # Retry the read only. Never log the parser's full response body.
                if attempt < 2:
                    LOG.warning("Incomplete playlist response for %s; retrying complete read (%d/3)",
                                playlist_id, attempt + 2)
                    time.sleep(attempt + 1)
                    continue
                # The pinned parser can also fail on an actually empty shelf.
                if not hidden_items and not _read_owned_playlist_slots(ytmusic, playlist_id):
                    return []
                raise RuntimeError(f"Incomplete YouTube Music playlist response for {playlist_id}") from None
            status = getattr(getattr(exc, "response", None), "status_code", None)
            transient = isinstance(exc, (
                json.JSONDecodeError, requests.exceptions.JSONDecodeError,
                requests.exceptions.Timeout, requests.exceptions.ConnectionError, TimeoutError, ConnectionError,
            )) or status in {408, 429, 500, 502, 503, 504} or (
                isinstance(exc, YTMusicServerError) and re.search(r"\bHTTP (?:408|429|500|502|503|504)\b", str(exc))
            )
            if transient and attempt < 2:
                LOG.warning("Transient playlist read failure for %s; retrying complete read (%d/3): %s",
                            playlist_id, attempt + 2, exc)
                time.sleep(attempt + 1)
                continue
            if "404" in str(exc):
                LOG.error(f"Playlist {playlist_id} not found (404). Please verify the ID is correct and the playlist is Public or Unlisted.")
            else:
                LOG.error(f"Failed to fetch playlist items for {playlist_id}: {exc}")
            raise RuntimeError(f"Failed to fetch YouTube Music playlist {playlist_id}") from exc

        tracks = playlist.get("tracks") if isinstance(playlist, dict) else None
        if not isinstance(tracks, list):
            raise RuntimeError(f"Playlist {playlist_id} response is missing a tracks list")
        items = []
        for index, track in enumerate(tracks, 1):
            track = track if isinstance(track, dict) else {}
            video_id, slot = track.get("videoId"), track.get("setVideoId")
            if not isinstance(video_id, str) or not video_id.strip() or not isinstance(slot, str) or not slot.strip():
                raise RuntimeError(f"Playlist {playlist_id} item {index} is missing videoId or setVideoId")
            items.append({"videoId": video_id, "setVideoId": slot})
        try:
            slots = _playlist_slots(items)
        except RuntimeError:
            previous = None
            if attempt == 2:
                raise
            # A paginated read can mix states while a move settles. Never deduplicate it.
            LOG.warning("Playlist %s returned duplicate setVideoIds; retrying complete read (%d/3)",
                        playlist_id, attempt + 2)
            time.sleep(attempt + 1)
            continue
        if playlist.get("id") and playlist["id"] != playlist_id:
            raise RuntimeError("Music returned a different playlist")
        # Without a duration, ytmusicapi can read "views • tracks" as "tracks • duration".
        reported_count = _playlist_track_count(playlist.get("duration"))
        if reported_count is None:
            reported_count = playlist.get("trackCount")
        numeric = isinstance(reported_count, int) or isinstance(reported_count, str) and reported_count.isdigit()
        count = int(reported_count) if numeric else None
        if not items and not hidden_items and count in (None, 0):
            if not _read_owned_playlist_slots(ytmusic, playlist_id):
                return []
            raise RuntimeError("Owner playlist still contains items")
        if verify_empty and (items or hidden_items):
            raise RuntimeError("Playlist has not been verified empty")
        if hidden_items:
            hidden_slots = {item["set_video_id"] for item in hidden_items if item.get("set_video_id")}
            hidden_ids = {item["video_id"] for item in hidden_items}
            if (str(reported_count) == str(len(items) + len(hidden_items))
                    and hidden_slots.isdisjoint(slots)
                    and hidden_ids.isdisjoint(row["videoId"] for row in items)):
                return items
            if attempt == 2:
                raise RuntimeError("Playlist count or visible slots no longer match confirmed hidden items")
            time.sleep(attempt + 1)
            continue
        if count is not None and count != len(items):
            message = f"Playlist {playlist_id} returned {len(items)} tracks but reports trackCount={reported_count}"
            if attempt < 2:
                # The count header can lag acknowledged edits. Retry only the read.
                LOG.warning("%s; retrying playlist read (%d/3)", message, attempt + 2)
                previous = (items, count)
                time.sleep(attempt + 1)
                continue
            if (items and count and not include_unavailable and expected_items is not None
                    and slots == _playlist_slots(expected_items)):
                LOG.warning("%s; complete ordered ownership receipts verify all %d tracks", message, len(items))
                return items
            if count > len(items) and previous == (items, count):
                mismatch = StablePlaylistCountMismatch(message, items, count)
                if include_unavailable or expected_items is not None and len(expected_items) == count:
                    return _complete_playlist_slots(ytmusic, playlist_id, mismatch)[0]
                raise mismatch
            raise RuntimeError(message)
        return items


def _deleted_video_reason(ytmusic, video_id):
    def removal_reason(player):
        status = player.get("playabilityStatus", {})
        if status.get("status") not in {"ERROR", "UNPLAYABLE"}:
            return ""
        renderer = status.get("errorScreen", {}).get("playerErrorMessageRenderer", {})
        messages = [status.get("reason", "")]
        for field in ("reason", "subreason"):
            label = renderer.get(field, {})
            messages.append(label.get("simpleText") or "".join(r.get("text", "") for r in label.get("runs", [])))
        return next((msg for msg in messages if re.search(
            r"\b(?:this (?:video|song) (?:has been|was) (?:deleted|removed by (?:the |its )?(?:uploader|owner))|"
            r"copyright (?:claim|removal request) by)\b|^(?:video|song) deleted[.!]?$|"
            r"(?:저작권[^.]{0,80}삭제|(?:업로더|게시자)[^.]{0,30}삭제)", msg, re.I)
            and not re.search(r"\b(?:country|region|territory)\b|국가|지역", msg, re.I)), "")

    player = _read_metadata_with_retry(ytmusic.get_song, video_id)
    if player.get("videoDetails", {}).get("videoId", video_id) != video_id:
        return ""
    reason = removal_reason(player)
    if reason or player.get("playabilityStatus", {}).get("status") not in {"ERROR", "UNPLAYABLE"}:
        return reason
    # Music can return a generic error while the public watch player names the removal.
    page = requests.get("https://www.youtube.com/watch", params={"v": video_id, "hl": "en"},
                        timeout=10, allow_redirects=False)
    if page.status_code != 200:
        return ""
    marker = re.search(r"\bytInitialPlayerResponse\s*=\s*(?=\{)", page.text)
    if not marker:
        return ""
    player, _ = json.JSONDecoder().raw_decode(page.text[marker.end():])
    if player.get("videoDetails", {}).get("videoId", video_id) != video_id:
        return ""
    return removal_reason(player)


def _read_public_playlist(playlist_id, ytmusic=None):
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.youtube import YoutubeTabIE

    class PlaylistTab(YoutubeTabIE):
        def _extract_video(self, renderer):
            entry = super()._extract_video(renderer)
            watch = renderer.get("navigationEndpoint", {}).get("watchEndpoint", {})
            entry["setVideoId"] = renderer.get("setVideoId") or watch.get("playlistSetVideoId")
            return entry

    with YoutubeDL({"extract_flat": True, "quiet": True, "cachedir": False,
                    "socket_timeout": 15, "retries": 2}) as reader:
        # The website includes removal slots for the owner even on unavailable rows.
        # Share the existing YouTube login only with the HTTPS playlist host.
        cookie = getattr(ytmusic, "headers", {}).get("Cookie", "")
        for pair in cookie.split(";"):
            name, sep, value = pair.strip().partition("=")
            if name and sep:
                reader.cookiejar.set_cookie(requests.cookies.create_cookie(
                    name, value, domain="www.youtube.com", secure=True))
        playlist = PlaylistTab(reader).extract("https://www.youtube.com/playlist?list=" + playlist_id)
        entries = list(playlist["entries"])
    if playlist.get("id") != playlist_id or playlist.get("_type") != "playlist":
        raise ValueError("YouTube returned a different playlist")
    return entries


def _read_owned_playlist_slots(ytmusic, playlist_id):
    from ytmusicapi.continuations import get_continuations_2025
    from ytmusicapi.navigation import (EDITABLE_PLAYLIST_DETAIL_HEADER, RESPONSIVE_HEADER, SECTION,
                                      SECTION_LIST_ITEM, TAB_CONTENT, TWO_COLUMN_RENDERER, nav)

    def request(body):
        return ytmusic._send_request("browse", body)

    response = request({"browseId": "VL" + playlist_id, "params": "wgYCCAA="})
    sections = nav(response, [*TWO_COLUMN_RENDERER, "secondaryContents", *SECTION, "contents"], True) or []
    shelves = [section["musicPlaylistShelfRenderer"] for section in sections if "musicPlaylistShelfRenderer" in section]
    if len(shelves) > 1 or any("continuationItemRenderer" in section or "musicResponsiveListItemRenderer" in section
                               for section in sections):
        raise ValueError("Music returned additional playlist items or pages")
    shelf = shelves[0] if shelves else {}
    owner = nav(response, [*TWO_COLUMN_RENDERER, *TAB_CONTENT, *SECTION_LIST_ITEM, *EDITABLE_PLAYLIST_DETAIL_HEADER], True) or {}
    if any(data.get("playlistId", playlist_id) != playlist_id for data in (owner, shelf)):
        raise ValueError("Music returned a different playlist")
    if not shelf.get("contents"):
        header = nav(owner, ["header", *RESPONSIVE_HEADER], True) or {}
        runs = header.get("secondSubtitle", {}).get("runs", [])
        counts = {_playlist_track_count(run.get("text")) for run in runs}
        if owner.get("playlistId") == playlist_id and counts - {None} == {0} and not shelf.get("continuations"):
            return []
        raise ValueError("Cannot verify an empty owner playlist")
    if (shelf.get("playlistId") or owner.get("playlistId")) != playlist_id:
        raise ValueError("Music did not return the target playlist shelf")

    def rows(contents):
        entries = []
        for item in contents:
            if "continuationItemRenderer" in item:
                continue
            renderer = item["musicResponsiveListItemRenderer"]
            data = renderer.get("playlistItemData", {})
            slot, video = data.get("playlistSetVideoId"), data.get("videoId")
            menu = renderer.get("menu", {}).get("menuRenderer", {}).get("items", [])
            for option in menu:
                endpoint = option.get("menuServiceItemRenderer", {}).get("serviceEndpoint", {}).get("playlistEditEndpoint", {})
                for action in endpoint.get("actions", []):
                    if action.get("action") == "ACTION_REMOVE_VIDEO" and endpoint.get("playlistId", playlist_id) == playlist_id:
                        slot, video = action.get("setVideoId") or slot, action.get("removedVideoId") or video
            title = nav(renderer, ["flexColumns", 0, "musicResponsiveListItemFlexColumnRenderer", "text", "runs", 0, "text"], True)
            entries.append({"id": video, "setVideoId": slot, "title": title})
        return entries

    entries = rows(shelf["contents"])
    if not entries:
        raise ValueError("Playlist shelf contains no identifiable items")
    entries.extend(get_continuations_2025(shelf, None, request, rows))
    return entries


def _complete_playlist_slots(ytmusic, playlist_id, mismatch, read_public=None):
    visible = {row["setVideoId"]: row for row in mismatch.items}
    for read in (lambda: _read_owned_playlist_slots(ytmusic, playlist_id),
                 read_public or (lambda: _read_public_playlist(playlist_id, ytmusic))):
        try:
            rows = read()
            if len(rows) != mismatch.count:
                raise ValueError(f"received {len(rows)} of {mismatch.count} slots")
            full = _audit_playlist_items([{"videoId": row["id"], "setVideoId": row["setVideoId"]} for row in rows])
            if [r["setVideoId"] for r in full if r["setVideoId"] in visible] != list(visible):
                raise ValueError("visible Music slots changed identity or order")
            deleted = [r["id"] for r in rows if r["setVideoId"] not in visible
                       and r.get("title") in {"Song deleted", "[Deleted video]", "삭제된 노래", "[삭제된 동영상]"}
                       and not r.get("channel_id") and not r.get("uploader")]
            visible_ids = {item["videoId"] for item in mismatch.items}
            return [visible.get(item["setVideoId"], item) for item in full], [v for v in deleted if v not in visible_ids]
        except Exception as exc:
            LOG.warning("Cannot establish all %d removal slots for %s (%s)", mismatch.count, playlist_id, type(exc).__name__)
    raise ValueError("Cannot identify every playlist slot, including unavailable items")


def _public_hidden_items(ytmusic, playlist_id, mismatch, entries=None):
    # YouTube's full playlist includes deleted rows that Music omits. Account for
    # the entire gap before adopting the current authenticated Music item IDs.
    if entries is None:
        entries = _read_public_playlist(playlist_id)
    if len(entries) != mismatch.count or any(not row or not row.get("id") for row in entries):
        raise ValueError("Public playlist does not cover the reported item count")
    removed = [row["id"] for row in entries if row.get("title") == "[Deleted video]"
               and not row.get("channel_id") and not row.get("uploader")]
    public_ids = [row["id"] for row in entries]
    music_ids = [row["videoId"] for row in mismatch.items]
    common = set(public_ids).intersection(music_ids)
    if (len(removed) != mismatch.count - len(mismatch.items) or len(set(removed)) != len(removed)
            or not set(removed).isdisjoint(music_ids) or any(public_ids.count(video) != 1 for video in removed)):
        raise ValueError("Public deleted entries do not explain the Music playlist count")
    if ((music_ids and not common)
            or [v for v in public_ids if v in common] != [v for v in music_ids if v in common]):
        raise ValueError("Public playlist and Music disagree on the order of shared videos")
    hidden = [{"video_id": video, "deletion_reason": "[Deleted video]", "source": "youtube_playlist"}
              for video in removed]
    if get_existing_playlist_items(ytmusic, playlist_id, hidden_items=hidden) != mismatch.items:
        raise RuntimeError("Music playlist changed during public deletion verification")
    LOG.info("Confirmed %d hidden deleted entries and %d visible playlist items", len(hidden), len(mismatch.items))
    return hidden


def _playlist_baseline(ytmusic, playlist_id):
    from hype_db import get_last_verified_playlist

    try:
        return get_existing_playlist_items(ytmusic, playlist_id), [], None
    except StablePlaylistCountMismatch as mismatch:
        @lru_cache(maxsize=1)
        def public_entries():
            return _read_public_playlist(playlist_id, ytmusic)

        try:
            full, deleted = _complete_playlist_slots(ytmusic, playlist_id, mismatch, public_entries)
            return full, [], deleted
        except ValueError:
            pass
        previous, hidden = get_last_verified_playlist(playlist_id)
        visible_slots = set(_playlist_slots(mismatch.items))
        missing = [row for row in previous if row["set_video_id"] not in visible_slots]
        retained = [row for row in previous if row["set_video_id"] in visible_slots]
        hidden_ids = [row["video_id"] for row in [*missing, *hidden]]
        if (not previous or _audit_playlist_items(retained) != mismatch.items
                or any(row.get("set_video_id") in visible_slots for row in hidden)
                or len(set(hidden_ids)) != len(hidden_ids)
                or not set(hidden_ids).isdisjoint(row["videoId"] for row in mismatch.items)
                or len(hidden) + len(missing) != mismatch.count - len(mismatch.items)):
            return mismatch.items, _public_hidden_items(ytmusic, playlist_id, mismatch, public_entries()), None
        for row in missing:
            try:
                reason = _deleted_video_reason(ytmusic, row["video_id"])
            except (requests.RequestException, YTMusicServerError, ValueError, TimeoutError) as exc:
                LOG.warning("Player could not confirm missing video %s: %s", row["video_id"], exc)
                reason = ""
            if not reason:
                return mismatch.items, _public_hidden_items(ytmusic, playlist_id, mismatch, public_entries()), None
            hidden.append({"video_id": row["video_id"], "set_video_id": row["set_video_id"],
                           "deletion_reason": reason})
        return mismatch.items, hidden, None


def _require_playlist_mutation_success(result: Any, operation: str) -> None:
    status = result.get("status", "") if isinstance(result, dict) else result
    if status in ("STATUS_SUCCEEDED", "SUCCEEDED"):
        return
    detail = {"status": status if isinstance(status, (str, int)) else type(status).__name__}
    if isinstance(result, dict):
        error = result.get("error")
        if isinstance(error, dict):
            detail["error_code"] = error.get("code")
        actions = result.get("actions")
        for action in actions if isinstance(actions, list) else []:
            if not isinstance(action, dict):
                continue
            runs = action
            for key in ("addToToastAction", "item", "notificationActionRenderer", "responseText", "runs"):
                runs = runs.get(key) if isinstance(runs, dict) else None
            message = "".join(row["text"] for row in runs if isinstance(row, dict) and isinstance(row.get("text"), str)) if isinstance(runs, list) else ""
            if message:
                detail["reason"] = message[:200]
    raise RuntimeError(f"YouTube Music playlist {operation} acknowledgement is missing or unsuccessful: "
                       + json.dumps(detail, ensure_ascii=False))


def _playlist_video_details(
    ytmusic: YTMusic, video_id: str, metadata_cache: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    cached = metadata_cache.get(video_id)
    if cached is not None:
        return cached
    response_received = False
    try:
        payload = _read_metadata_with_retry(ytmusic.get_song, video_id)
        response_received = True
        if not isinstance(payload, dict) or not isinstance(payload.get("videoDetails"), dict):
            raise ValueError("response is missing videoDetails")
        video = payload["videoDetails"]
        if video.get("videoId") != video_id:
            raise ValueError("videoDetails does not match the requested video ID")
        raw_title = video.get("title")
        raw_author = video.get("author")
        length_seconds = int(video.get("lengthSeconds") or 0)
        if (
            not isinstance(raw_title, str) or not raw_title.strip()
            or not isinstance(raw_author, str) or not raw_author.strip()
            or length_seconds <= 0
        ):
            raise ValueError("videoDetails is missing title, author, or duration")
        details = {
            "video_id": video_id,
            "title": raw_title,
            "normalized_title": _normalize_substitution_title(raw_title),
            "author": raw_author,
            "channel_id": video.get("channelId") or "",
            "normalized_author": _normalize_substitution_title(raw_author),
            "length_seconds": length_seconds,
            "music_video_type": str(video.get("musicVideoType") or ""),
            "error": "",
        }
    except Exception as exc:
        details = {
            "video_id": video_id,
            "title": "", "normalized_title": "", "author": "", "normalized_author": "",
            "length_seconds": 0, "music_video_type": "",
            "error": f"{type(exc).__name__}: {exc}",
            "metadata_missing": response_received and isinstance(exc, (ValueError, TypeError)),
        }
    if not details["error"]:
        metadata_cache[video_id] = details
    return details


def get_verified_video_metadata(
    ytmusic: YTMusic,
    video_id: str,
    *,
    metadata_cache: dict[str, dict[str, Any]] | None = None,
    missing_languages: list[str] | None = None,
) -> dict[str, Any] | None:
    """Read current, exact-video bilingual metadata without persistent cache writes.

    Missing identity is inconclusive (None); API errors propagate so callers
    cannot turn an outage into a cache rejection and an unrelated fresh match.
    The supplied cache belongs to one execution, never to the persistent alias DB.
    """
    cache = metadata_cache if metadata_cache is not None else {}
    cache_key = f"verified:{video_id}"
    if cache_key in cache:
        return cache[cache_key]["metadata"]
    base = _playlist_video_details(ytmusic, video_id, cache)
    if base["error"]:
        if not base.get("metadata_missing"):
            raise RuntimeError(f"Unable to verify video {video_id}: {base['error']}")
        return None

    details = {
        "video_id": video_id,
        "title": base["title"], "artist": base["author"], "album": "",
        "length_seconds": base["length_seconds"],
        "music_video_type": base["music_video_type"],
    }
    artist_ids: set[str] | None = None
    names_by_id: dict[str, list[str]] = {}
    try:
        for language in ("ko", "en"):
            client_key = f"verified_client:{language}"
            if client_key not in cache:
                cache[client_key] = {"client": make_ytmusic(None, language=language)}
            client = cache[client_key]["client"]
            payload = _watch_playlist_for_metadata(client, video_id)
            tracks = payload.get("tracks") if isinstance(payload, dict) else None
            exact_tracks = [
                row for row in tracks if isinstance(row, dict) and row.get("videoId") == video_id
            ] if isinstance(tracks, list) else []
            if (missing_languages is not None and not exact_tracks and isinstance(tracks, list)
                    and tracks and all(isinstance(row, dict) and isinstance(row.get("videoId"), str)
                                       and row["videoId"].strip() and isinstance(row.get("title"), str)
                                       and row["title"].strip() for row in tracks)
                    and len({row["videoId"] for row in tracks}) == len(tracks)):
                missing_languages.append(language)
                continue
            if len(exact_tracks) != 1:
                return None
            track = exact_tracks[0]
            artists = track.get("artists")
            title = track.get("title")
            if isinstance(artists, list):
                # The watch parser includes unlinked view/like/year labels in
                # artists. Ignore only these numeric display tokens; an actual
                # artist name without an ID remains inconclusive.
                artists = [
                    artist for artist in artists
                    if not (
                        isinstance(artist, dict) and artist.get("id") is None
                        and isinstance(artist.get("name"), str)
                        and re.fullmatch(
                            r"(?:(?:조회수|좋아요)\s*\d[\d.,]*\s*[천만억]?\s*[회개]"
                            r"|(?:19|20)\d{2}년?"
                            r"|\d[\d.,]*\s*[KMB]?\s*(?:views?|likes?))",
                            artist["name"].strip(), re.IGNORECASE,
                        )
                    )
                ]
            if (
                not isinstance(title, str) or not title.strip()
                or not isinstance(artists, list) or not artists
                or any(
                    not isinstance(artist, dict)
                    or not isinstance(artist.get("id"), str) or not artist["id"].strip()
                    or not isinstance(artist.get("name"), str) or not artist["name"].strip()
                    for artist in artists
                )
            ):
                return None
            ids = {artist["id"] for artist in artists}
            if artist_ids is not None and ids != artist_ids:
                return None
            artist_ids = ids
            localized_names = []
            for artist in artists:
                artist_key = f"verified_artist:{language}:{artist['id']}"
                if artist_key not in cache:
                    name = _artist_name_for_metadata(client, artist["id"])
                    if not isinstance(name, str) or not name.strip():
                        return None
                    cache[artist_key] = {"name": name}
                name = cache[artist_key].get("name")
                localized_names.append(name)
                names_by_id.setdefault(artist["id"], []).extend([artist["name"], name])
            album = track.get("album")
            album_name = album.get("name") if isinstance(album, dict) else ""
            details[f"title_{language}"] = title
            details[f"artist_{language}"] = ", ".join(localized_names)
            details[f"album_{language}"] = album_name if isinstance(album_name, str) else ""
    except Exception as exc:
        raise RuntimeError(f"Unable to retrieve verified metadata for {video_id}: {exc}") from exc

    if missing_languages:
        return None
    details["artist_ids"] = sorted(artist_ids or ())
    details["artist_names_by_id"] = {
        artist_id: unique_values(names) for artist_id, names in names_by_id.items()
    }
    # Preserve the caller's locale when repairing canonical metadata, while
    # using the verified performer rather than get_song's uploader/author.
    language = getattr(ytmusic, "language", "ko")
    language = language if language in ("ko", "en") else "ko"
    details["title"] = details[f"title_{language}"]
    details["artist"] = details[f"artist_{language}"]
    details["album"] = details[f"album_{language}"] or details["album_ko"] or details["album_en"]
    cache[cache_key] = {"metadata": details}
    return details


def _compare_playlist_artists(ytmusic, expected_id, actual_id, cache):
    # The uploader in get_song can represent several artists. Use verified watch identities.
    missing = []
    try:
        expected = get_verified_video_metadata(ytmusic, expected_id, metadata_cache=cache, missing_languages=missing)
        actual = get_verified_video_metadata(ytmusic, actual_id, metadata_cache=cache)
    except RuntimeError as exc:
        return {"error": str(exc)}, False
    identity = {"expected": expected, "actual": actual}
    if not expected or not actual:
        identity["error"] = "artist_identity_missing"
        if missing == ["ko", "en"] and actual and actual["artist_ids"]:
            identity["error"] = "requested_artist_identity_unavailable"
        return identity, False
    return identity, bool(expected["artist_ids"] and expected["artist_ids"] == actual["artist_ids"])


def _watch_counterpart(ytmusic, video_id, video_type, cache):
    """Use only the exact track in the publisher's queue, never a recommendation."""
    key = f"counterpart:{video_type}:{video_id}"
    if key not in cache:
        tracks = _watch_playlist_for_metadata(ytmusic, video_id).get("tracks") or []
        exact = [t for t in tracks if t.get("videoId") == video_id]
        if len(exact) != 1 or exact[0].get("videoType") != video_type:
            raise ValueError("Cannot verify the requested watch track and type")
        other = exact[0].get("counterpart") or {}
        cache[key] = (other.get("videoId"), other.get("videoType"))
    other_id, other_type = cache[key]
    target_type = substitution.OMV if video_type == substitution.ATV else substitution.ATV
    return other_id if other_type == target_type else None


def _verify_video_audio_pair(ytmusic, video, audio, kind, identity, cache):
    """Extra proof for an omitted credit, localized title or longer video intro."""
    mv = _watch_counterpart(ytmusic, audio["video_id"], substitution.ATV, cache)
    if not mv or (kind != "distributor_mv" and mv != video["video_id"]):
        return False
    if _watch_counterpart(ytmusic, mv, substitution.OMV, cache) != audio["video_id"]:
        return False
    identity["linked_music_video"] = mv
    source, target = identity["expected"], identity["actual"]
    if kind == "distributor_mv":
        if source["artist_ids"] != [video["channel_id"]]:
            return False
        official = get_verified_video_metadata(ytmusic, mv, metadata_cache=cache)
        return substitution.distributor_credits_match(video, target, official)
    if source["artist_ids"] and source["artist_ids"] == target["artist_ids"]:
        return True
    if kind == "localized_live":
        return substitution.live_credits_match(source, target, audio["title"])
    # Music may omit featured artists from the audio. Do not accept an
    # unrelated or additional artist, or simultaneously relax the duration.
    return (abs(video["length_seconds"] - audio["length_seconds"]) <= 2
            and bool(target["artist_ids"]) and set(target["artist_ids"]) < set(source["artist_ids"]))


def _compare_substitution(ytmusic, expected_id, actual_id, cache):
    expected = _playlist_video_details(ytmusic, expected_id, cache)
    actual = _playlist_video_details(ytmusic, actual_id, cache)
    kind = substitution.title_candidate(expected, actual, ALIASES.music_distributors)
    title_matches = bool(kind)
    left, right = expected["length_seconds"], actual["length_seconds"]
    tolerance = max(10, round(max(left, right) * 0.05)) if left and right else 0
    if kind == "distributor_mv":
        tolerance = min(tolerance, 2)
    duration_matches = bool(left and right) and abs(left - right) <= tolerance
    version_matches = not _has_recording_version_mismatch([expected["title"]], [actual["title"]])
    video_to_audio = (expected["music_video_type"] == substitution.OMV
                      and actual["music_video_type"] == substitution.ATV)
    mv_tolerance = min(25, round(right * 0.10))
    longer_video = (video_to_audio and kind == "exact" and not version_signature(expected["title"])
                    and tolerance < left - right <= mv_tolerance)
    author_matches = False
    identity = {"status": "not_checked", "reason": "title_duration_or_version_not_verified"}
    if expected["error"] or actual["error"]:
        reason = "metadata_error"
    elif not version_matches:
        reason = "version_mismatch"
    elif not title_matches:
        reason = "title_mismatch"
    elif not duration_matches and not longer_video:
        reason = "duration_mismatch"
    else:
        identity, author_matches = _compare_playlist_artists(ytmusic, expected_id, actual_id, cache)
        needs_pair = kind != "exact" or longer_video or (video_to_audio and not author_matches)
        if needs_pair and "error" not in identity:
            try:
                verified = _verify_video_audio_pair(ytmusic, expected, actual, kind, identity, cache)
            except Exception as exc:
                identity["error"] = f"Counterpart lookup failed: {type(exc).__name__}"
                verified = False
            if verified and longer_video:
                tolerance = mv_tolerance
                duration_matches = True
            author_matches = verified
        if identity.get("error") == "requested_artist_identity_unavailable":
            reason = identity["error"]
        elif "error" in identity:
            reason = "metadata_error"
        elif not duration_matches:
            reason = "duration_mismatch"
        else:
            reason = "metadata_equivalent" if author_matches else "author_mismatch"
    return {
        "accepted": reason == "metadata_equivalent", "reason": reason,
        "expected": expected, "actual": actual, "artist_identity": identity,
        "checks": {"title": title_matches, "title_match": kind, "duration": duration_matches,
                   "duration_tolerance_seconds": tolerance, "author": author_matches, "version": version_matches},
    }


def _compare_playlist_video_ids(
    ytmusic: YTMusic, expected: list[str], actual: list[str], *,
    metadata_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare every position and retain evidence for each ID substitution."""
    cache = metadata_cache if metadata_cache is not None else {}
    expected_ids, actual_ids = set(expected), set(actual)
    differences = []
    for position, (wanted, found) in enumerate(zip_longest(expected, actual, fillvalue=""), 1):
        if wanted == found:
            continue
        # Missing or misplaced IDs can be rejected without looking up song metadata.
        if not wanted or not found or wanted in actual_ids or found in expected_ids:
            checks = {"title": False, "duration": False, "author": False}
            if wanted and found:
                reason = "order_mismatch"
                checks["version"] = False
            else:
                reason = "missing_expected_id" if not wanted else "missing_actual_id"
            result = {"accepted": False, "reason": reason, "expected": None, "actual": None, "checks": checks}
        else:
            result = _compare_substitution(ytmusic, wanted, found, cache)
        differences.append({"position": position, "expected_id": wanted, "actual_id": found, **result})
    return {
        "matches": len(expected) == len(actual) and all(row["accepted"] for row in differences),
        "expected_count": len(expected), "actual_count": len(actual), "differences": differences,
    }


def _compare_playlist_items(ytmusic, target, items, cache=None):
    return _compare_playlist_video_ids(ytmusic, target, [row["videoId"] for row in items], metadata_cache=cache)


def _metadata_unavailable(comparison):
    return any(row["reason"] in {"metadata_error", "requested_artist_identity_unavailable"}
               for row in comparison["differences"])


class PlaylistMutationUncertain(RuntimeError):
    """An attempted mutation lacks durable, complete acknowledgement. Never replay it."""


class PlaylistObservationUnavailable(RuntimeError):
    """Acknowledged edits await observation; a read outage must not trigger rollback writes."""


class PlaylistPublicationBlocked(RuntimeError):
    """An earlier recovery claim prevents publication before a new audit exists."""


class PlaylistIdentityRejected(RuntimeError):
    def __init__(self, comparison: dict[str, Any], actual: list[dict[str, str]]):
        super().__init__("Playlist song identity verification failed")
        self.comparison, self.actual = comparison, actual


def _playlist_slots(items: list[dict[str, str]]) -> list[str]:
    slots = [item["setVideoId"] for item in items]
    if len(set(slots)) != len(slots):
        raise RuntimeError("Playlist contains duplicate setVideoIds; ownership is ambiguous")
    return slots


def _same_owned_slots(actual: list[dict[str, str]], expected: list[dict[str, str]]) -> bool:
    # An owned slot may expose a provider-substituted video ID. This proves item
    # ownership only; _compare_playlist_video_ids still decides song identity.
    return _playlist_slots(actual) == _playlist_slots(expected)


def _addition_receipts(result: Any, requested: list[str]) -> list[dict[str, str]]:
    _require_playlist_mutation_success(result, "addition")
    rows = result.get("playlistEditResults") if isinstance(result, dict) else None
    if not isinstance(rows, list) or len(rows) != len(requested) or len(set(requested)) != len(requested):
        raise ValueError("Addition receipt does not cover each unique requested ID")
    mapped: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Addition receipt is incomplete")
        video_id, slot = row.get("videoId"), row.get("setVideoId")
        if not isinstance(video_id, str) or not isinstance(slot, str) or not slot.strip():
            raise ValueError("Addition receipt is missing videoId or setVideoId")
        if video_id not in requested or video_id in mapped:
            raise ValueError("Addition receipt has ambiguous request-to-item mapping")
        mapped[video_id] = {"videoId": video_id, "setVideoId": slot}
    items = [mapped[video_id] for video_id in requested]
    _playlist_slots(items)
    return items


def _observe_playlist_transition(ytmusic, playlist_id, expected, *, hidden_items=(), prior_orders=()):
    for attempt in range(3):
        try:
            actual = get_existing_playlist_items(ytmusic, playlist_id, expected_items=expected, hidden_items=hidden_items)
        except Exception as exc:
            raise PlaylistObservationUnavailable(f'Playlist transition awaits a complete observation: {exc}') from exc
        slots = _playlist_slots(actual)
        if slots == _playlist_slots(expected):
            return actual
        if slots not in prior_orders:
            raise RuntimeError("Playlist slots changed outside the audited mutation; refusing further mutation")
        if attempt < 2:
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError("Playlist slots/order differ from the acknowledged mutation")


def _stationary_playlist_slots(current: list[str], target: list[str]) -> set[str]:
    # Keep a longest ordered subsequence so a rank rotation needs only one move.
    positions = {slot: index for index, slot in enumerate(target)}
    tails, indices, previous = [], [], [-1] * len(current)
    for index, slot in enumerate(current):
        position = bisect_left(tails, positions[slot])
        if position:
            previous[index] = indices[position - 1]
        if position == len(tails):
            tails.append(positions[slot])
            indices.append(index)
        else:
            tails[position], indices[position] = positions[slot], index
    kept = set()
    index = indices[-1] if indices else -1
    while index >= 0:
        kept.add(current[index])
        index = previous[index]
    return kept


def _playlist_moves(current, target):
    stationary = _stationary_playlist_slots(current, target)
    successor, moves = "", []
    for slot in reversed(target):
        if slot not in stationary:
            moves.append((slot, successor))
        successor = slot
    return moves


def _send_playlist_edit(ytmusic, playlist_id, before, operation, chunk, *, evidence, phase, order,
                        hidden_items=(), allow_duplicates=False, prefix_comparison=None, clearing=False):
    """Commit intent, send once, then commit the receipt before another edit can begin."""
    event = {"phase": phase, "operation": operation, "chunk_order": order, "attempt": 1}
    proof = {}
    if operation == "move_batch":
        if not 1 <= len(chunk) <= 50 or len({slot for slot, _ in chunk}) != len(chunk):
            raise ValueError("Move batch must contain 1–50 distinct owned items")
        slots = _playlist_slots(before)
        prior_orders, actions = [], []
        for slot, successor in chunk:
            prior_orders.append(slots.copy())
            _move_playlist_slot(slots, slot, successor)
            action = {"action": "ACTION_MOVE_VIDEO_BEFORE", "setVideoId": slot}
            if successor:
                action["movedSetVideoIdSuccessor"] = successor
            actions.append(action)
        by_slot = {item["setVideoId"]: item for item in before}
        after = [by_slot[slot] for slot in slots]
        event["items"] = [by_slot[slot] for slot, _ in chunk]
        event["moves"] = [{"set_video_id": slot, "successor_set_video_id": dst} for slot, dst in chunk]
    elif operation == "add":
        event["items"] = [{"videoId": video} for video in chunk]
        if prefix_comparison is not None:
            proof = {"verification_matches": prefix_comparison["matches"], "differences": prefix_comparison["differences"]}
    elif operation == "remove":
        event["items"] = chunk
        if clearing:
            proof["reconciliation_action"] = "clear_for_refill"
    else:
        raise ValueError(f"Unknown playlist edit: {operation}")

    intent = evidence({**event, "state": "intent", "before_items": before, **proof})
    receipt = {**event, "intent_seq": intent["seq"]}
    try:
        if operation == "add":
            result = ytmusic.add_playlist_items(playlist_id, chunk, duplicates=allow_duplicates)
            acknowledged = _addition_receipts(result, chunk)
            after = before + acknowledged
            _playlist_slots(after)
        elif operation == "remove":
            # Use the current provider ID for each selected slot, even after a substitution.
            selected = {item["setVideoId"] for item in chunk}
            acknowledged = [item for item in before if item["setVideoId"] in selected]
            result = ytmusic.remove_playlist_items(playlist_id, acknowledged)
            _require_playlist_mutation_success(result, "removal")
            after = [item for item in before if item["setVideoId"] not in selected]
        else:
            ytmusic._check_auth()
            result = ytmusic._send_request("browse/edit_playlist", {"playlistId": playlist_id, "actions": actions})
            _require_playlist_mutation_success(result, "move")
            # A batch-level success alone does not prove every move was applied.
            observed = _observe_playlist_transition(ytmusic, playlist_id, after, hidden_items=hidden_items,
                                                     prior_orders=prior_orders)
            acknowledged = event["items"]
        evidence({**receipt, "state": "ack", "items": acknowledged, "after_items": after})
    except Exception as exc:
        try:
            evidence({**receipt, "state": "ambiguous", "error": f"{type(exc).__name__}: {exc}"})
        except Exception:
            LOG.error("Unable to record ambiguous mutation; durable intent remains unresolved")
        label = "Move batch" if operation == "move_batch" else operation
        raise PlaylistMutationUncertain(
            f"{label} acknowledgement is uncertain; automatic retry/restore is forbidden"
        ) from exc
    return observed if operation == "move_batch" else after


def _replace_playlist_contents(
    ytmusic: YTMusic,
    playlist_id: str,
    current_items: list[dict[str, str]],
    target_video_ids: list[str],
    *,
    evidence: Any,
    phase: str,
    allow_duplicates: bool = False,
    remove_items: list[dict[str, str]],
    require_exact_items: bool = False, hidden_items=(),
) -> list[dict[str, str]]:
    """Mutate once per durably recorded intent; retain every acknowledged slot."""
    if len(set(target_video_ids)) != len(target_video_ids):
        raise RuntimeError("Cannot prove receipt order for duplicate requested IDs")
    expected = list(current_items)
    _playlist_slots(expected)
    removals = list(remove_items)
    if removals:
        selected = set(_playlist_slots(removals))
        if [item for item in expected if item["setVideoId"] in selected] != removals:
            raise RuntimeError("Selected removals do not belong to the exact current snapshot")
    for operation, items in (("remove", removals), ("add", target_video_ids)):
        for chunk_order, chunk in enumerate(chunked(items, 50), 1):
            before = _observe_playlist_transition(ytmusic, playlist_id, expected, hidden_items=hidden_items)
            if require_exact_items and before != expected:
                raise RuntimeError("Playlist video identity changed after fallback verification")
            after = _send_playlist_edit(ytmusic, playlist_id, before, operation, chunk, phase=phase,
                                        order=chunk_order, evidence=evidence, allow_duplicates=allow_duplicates)
            LOG.info("Acknowledged %s of %d playlist items", operation, len(chunk))
            expected = _observe_playlist_transition(ytmusic, playlist_id, after, hidden_items=hidden_items,
                                                     prior_orders=[_playlist_slots(before)])
    return expected


class _ClearProgress:
    """Only a shrinking remainder can replace the expected order during a full clear."""

    def __init__(self):
        self.removed = set()
        self.before_count = 0

    def record(self, before):
        self.before_count = len(before)
        self.removed.update(_playlist_slots(before[:50]))

    def advanced(self, items):
        return len(items) < self.before_count and self.removed.isdisjoint(_playlist_slots(items))


def _clear_for_refill(ytmusic, playlist_id, current, evidence, phase, progress=None):
    progress = progress or _ClearProgress()
    order = 0
    while current:
        order += 1
        _send_playlist_edit(ytmusic, playlist_id, current, "remove", current[:50],
                            evidence=evidence, phase=phase, order=order, clearing=True)
        progress.record(current)
        for attempt in range(3):
            current = get_existing_playlist_items(ytmusic, playlist_id, include_unavailable=True)
            if progress.advanced(current):
                break
            if attempt < 2:
                time.sleep(attempt + 1)
        else:
            raise PlaylistObservationUnavailable("Playlist did not shrink after acknowledged removal")
    get_existing_playlist_items(ytmusic, playlist_id, verify_empty=True)
    LOG.info("Verified empty playlist %s after clearing %d slots; starting ordered refill", playlist_id, len(progress.removed))


def _partial_policy(requested, excluded):
    if not excluded:
        return {}
    excluded = sorted(excluded, key=lambda row: row["position"])
    positions = {row["position"] for row in excluded}
    effective = [video for pos, video in enumerate(requested, 1) if pos not in positions]
    if not effective:
        raise RuntimeError("No verified tracks remain for partial publication")
    return {"publication_mode": "partial", "effective_video_ids": effective, "excluded_items": excluded}


def _hidden_policy(requested, hidden, reset_ids=None):
    ids = set(reset_ids) if reset_ids is not None else {item["video_id"] for item in hidden}
    return _partial_policy(requested, [
        {"position": pos, "requested_video_id": video, "actual_video_id": None, "reason": "confirmed_deleted_hidden"}
        for pos, video in enumerate(requested, 1) if video in ids])


_IDENTITY_MISMATCHES = {"title_mismatch", "author_mismatch", "version_mismatch", "duration_mismatch"}
_ARTIST_EXCLUSIONS = {"requested_artist_identity_unavailable", "artist_identity_missing"}


def _identity_review_required(differences):
    return any(not row.get("accepted") and row.get("reason") in _IDENTITY_MISMATCHES for row in differences)


def _record_observation(evidence, phase, items, **fields):
    evidence({"phase": phase, "operation": "observe", "state": "verified",
              "chunk_order": 0, "attempt": 1, "items": items, **fields})


def _exclusion_reason(row):
    # Only a successful title/version/duration check reaches artist verification.
    # A missing identity in the response is distinct from a failed API request.
    if row["reason"] == "metadata_error" and row.get("artist_identity", {}).get("error") == "artist_identity_missing":
        return "artist_identity_missing"
    return row["reason"]


def _exclude_substitutions(requested, policy, rejected):
    positions = {video: pos for pos, video in enumerate(requested, 1)}
    excluded = list(policy.get("excluded_items", []))
    for row in rejected:
        video = row["expected_id"]
        excluded.append({"position": positions[video], "requested_video_id": video,
                         "actual_video_id": row["actual_id"], "reason": _exclusion_reason(row)})
    return _partial_policy(requested, excluded)


def _can_omit_substitution(row, acknowledged):
    reason = _exclusion_reason(row)
    return reason in _IDENTITY_MISMATCHES or (acknowledged and reason in _ARTIST_EXCLUSIONS)


def _acknowledged_additions(payload):
    slots = {}
    for event in payload.get("events", []):
        if event.get("phase") in {"publish", "reconcile"} and (event.get("operation"), event.get("state")) == ("add", "ack"):
            slots.update((row["set_video_id"], row["video_id"]) for row in event["items"])
    return slots


def _select_playlist_slots(ytmusic, current, target, preferred_items, cache):
    """Reserve all exact IDs first. Only unused slots may supply a verified alias."""
    preferred = set(_playlist_slots(preferred_items or []))
    candidates = sorted(current, key=lambda item: item["setVideoId"] not in preferred)
    available = {item["setVideoId"]: item["videoId"] for item in candidates}
    exact = {}
    for slot, video in available.items():
        exact.setdefault(video, slot)
    selected = {video: exact[video] for video in target if video in exact}
    for slot in selected.values():
        del available[slot]

    def details(video, role):
        info = _playlist_video_details(ytmusic, video, cache)
        if info["error"]:
            raise RuntimeError(f"Cannot verify {role} video {video}; preserving existing items: {info['error']}")
        return info

    for video in target:
        if not available:
            break
        if video in selected:
            continue
        wanted = details(video, "requested")
        for slot, actual in available.items():
            if not substitution.title_candidate(wanted, details(actual, "existing"), ALIASES.music_distributors):
                continue
            comparison = _compare_playlist_video_ids(ytmusic, [video], [actual], metadata_cache=cache)
            if _metadata_unavailable(comparison):
                raise PlaylistIdentityRejected(comparison, current)
            if comparison["matches"]:
                selected[video] = slot
                break
        if video in selected:
            del available[selected[video]]
    return selected


def _sync_playlist_contents(
    ytmusic: YTMusic, playlist_id: str, current_items: list[dict[str, str]], target_video_ids: list[str],
    *, evidence: Any, phase: str, metadata_cache: dict[str, Any] | None = None,
    allow_partial: bool = False, preferred_items: list[dict[str, str]] | None = None,
    policy=None, hidden_items=(),
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Verify additions before removing obsolete owned slots, then move only changed ranks."""
    if len(set(target_video_ids)) != len(target_video_ids):
        raise RuntimeError("Cannot prove delta order for duplicate requested IDs")
    requested = target_video_ids
    policy = policy or {}
    target_video_ids = policy.get("effective_video_ids", requested)
    cache = metadata_cache if metadata_cache is not None else {}
    expected = _audit_playlist_items(current_items)
    selected = _select_playlist_slots(ytmusic, expected, target_video_ids, preferred_items, cache)
    retained = len(selected)

    def replace_and_read(items, *, add=(), remove=(), exact=False):
        receipts = _replace_playlist_contents(
            ytmusic, playlist_id, items, add, remove_items=remove, evidence=evidence, phase=phase,
            hidden_items=hidden_items, allow_duplicates=phase == "restore", require_exact_items=exact,
        )
        return _observe_playlist_transition(ytmusic, playlist_id, receipts, hidden_items=hidden_items)

    missing = [video_id for video_id in target_video_ids if video_id not in selected]
    for chunk in chunked(missing, 50):
        prefix = len(expected)
        expected = replace_and_read(expected, add=chunk)
        additions = expected[prefix:]
        comparison = _compare_playlist_items(ytmusic, chunk, additions, cache)
        rejected = [row for row in comparison["differences"] if not row["accepted"]]
        rejected_positions = {row["position"] for row in rejected}
        if rejected:
            if (not allow_partial or any(not _can_omit_substitution(row, True) for row in rejected)
                    or len(policy.get("excluded_items", [])) + len(rejected) == len(requested)):
                raise PlaylistIdentityRejected(comparison, expected)
            policy = _exclude_substitutions(requested, policy, rejected)
            _record_observation(evidence, phase, expected, verification_matches=False, observation_complete=True,
                                differences=comparison["differences"], **policy)
            removals = [item for pos, item in enumerate(additions, 1) if pos in rejected_positions]
            expected = replace_and_read(expected, remove=removals, exact=True)
        for pos, (video_id, item) in enumerate(zip(chunk, additions), 1):
            if pos not in rejected_positions:
                selected[video_id] = item["setVideoId"]
    effective = policy.get("effective_video_ids", target_video_ids)
    current = _observe_playlist_transition(ytmusic, playlist_id, expected, hidden_items=hidden_items)
    by_slot = {item["setVideoId"]: item for item in current}
    target_slots = [selected[video_id] for video_id in effective]
    comparison = _compare_playlist_items(ytmusic, effective, (by_slot[slot] for slot in target_slots), cache)
    if not comparison["matches"]:
        raise PlaylistIdentityRejected(comparison, current)
    kept = set(target_slots)
    obsolete = [item for item in current if item["setVideoId"] not in kept]
    expected = replace_and_read(current, remove=obsolete)
    moves = _playlist_moves(_playlist_slots(expected), target_slots)
    move_requests = 0
    for move_requests, batch in enumerate(chunked(moves, 50), 1):
        before = _observe_playlist_transition(ytmusic, playlist_id, expected, hidden_items=hidden_items)
        expected = _send_playlist_edit(ytmusic, playlist_id, before, "move_batch", batch,
            evidence=evidence, phase=phase, hidden_items=hidden_items, order=move_requests)
        LOG.info("Acknowledged playlist move batch: %d moves in one request; complete order verified", len(batch))
    if _playlist_slots(expected) != target_slots:
        raise RuntimeError("Delta publication did not reach the requested slot order")
    LOG.info("Delta playlist update: retained=%d added=%d removed=%d moved=%d move_requests=%d",
             retained, len(missing), len(obsolete), len(moves), move_requests)
    return expected, policy


def _read_edited_playlist(ytmusic, playlist_id, expected, hidden, rebuilding=False):
    # An unavailable read after acknowledged edits must not trigger more writes.
    try:
        return get_existing_playlist_items(ytmusic, playlist_id, expected_items=expected,
                                           hidden_items=hidden, include_unavailable=rebuilding)
    except Exception as exc:
        raise PlaylistObservationUnavailable("Acknowledged changes await a complete playlist observation") from exc


def _publish_without_unverified_substitutions(
    ytmusic: YTMusic, playlist_id: str, requested: list[str], actual: list[dict[str, str]],
    comparison: dict[str, Any], *, evidence: Any, policy=None, added_slots=None, hidden_items=(),
) -> tuple[list[dict[str, str]], dict[str, Any], dict[str, Any]] | None:
    """Omit only observed bad substitutions; preserve every verified slot/order."""
    rejected = [row for row in comparison["differences"] if not row["accepted"]]
    policy = policy or {}
    target = policy.get("effective_video_ids", requested)
    if not rejected or len(actual) != len(target):
        return None
    positions = set()
    for row in rejected:
        acknowledged = added_slots and added_slots.get(actual[row["position"] - 1]["setVideoId"]) == row["expected_id"]
        if not _can_omit_substitution(row, acknowledged):
            return None
        positions.add(row["position"])
    if len(positions) == len(target):
        return None  # A total failure is not a usable partial publication.
    policy = _exclude_substitutions(requested, policy, rejected)
    effective = policy["effective_video_ids"]
    fresh = _read_edited_playlist(ytmusic, playlist_id, actual, hidden_items)
    if fresh != actual:
        raise RuntimeError("Playlist changed after fallback planning; refusing omission")
    # Save the reduced target before deletion so an interrupted run can resume it.
    _record_observation(evidence, "publish", fresh, verification_matches=False, observation_complete=True,
                        differences=comparison["differences"], **policy)
    removed = [item for pos, item in enumerate(fresh, 1) if pos in positions]
    expected = _replace_playlist_contents(
        ytmusic, playlist_id, fresh, [], evidence=evidence, phase="publish", hidden_items=hidden_items,
        remove_items=removed, require_exact_items=True,
    )
    remaining = _read_edited_playlist(ytmusic, playlist_id, expected, hidden_items)
    if remaining != expected:
        raise RuntimeError("Partial publication differs from the acknowledged retained items")
    verified = _compare_playlist_items(ytmusic, effective, remaining)
    if not verified["matches"]:
        raise RuntimeError("Retained playlist items failed partial-publication verification")
    return remaining, verified, {**policy, "differences": comparison["differences"]}


def _audit_playlist_items(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list):
        raise RuntimeError("Audit is missing a complete playlist item list")
    normalized = []
    for item in items:
        if not isinstance(item, dict):
            raise RuntimeError("Invalid audit playlist item")
        video_id = item.get("videoId") or item.get("video_id")
        slot = item.get("setVideoId") or item.get("set_video_id")
        if not isinstance(video_id, str) or not video_id.strip() or not isinstance(slot, str) or not slot.strip():
            raise RuntimeError("Audit playlist item is missing identity/ownership fields")
        normalized.append({"videoId": video_id, "setVideoId": slot})
    _playlist_slots(normalized)
    return normalized


def _recoverable_playlist_items(run: dict[str, Any], progress=None) -> list[dict[str, str]]:
    """Replay durable receipts, never infer ownership from matching raw IDs."""
    from hype_db.store import _check_playlist_receipt, _normalize_playlist_evidence_event

    payload = run.get("recovery_payload") or {}
    baseline = (payload.get("snapshot") or {}).get("existing_items")
    if run.get("evidence_version") != 1 or not isinstance(baseline, list):
        raise RuntimeError("Legacy audit has no complete item ownership evidence")
    expected = _audit_playlist_items(baseline)
    clearing = payload["snapshot"].get("reset_deleted_ids") is not None
    progress = progress or _ClearProgress()
    seen_slots = set(_playlist_slots(expected))
    pending = None
    for event in payload.get("events", []):
        if event.get("operation") not in {"remove", "add", "move", "move_batch"}:
            continue
        if event.get("state") == "ambiguous":
            raise RuntimeError("Mutation acknowledgement is ambiguous; manual review required")
        if event.get("state") == "intent":
            before = _audit_playlist_items(event.get("before_items"))
            if event.get("reconciliation_action") == "clear_for_refill":
                if (not clearing or event["operation"] != "remove" or event["phase"] not in {"publish", "reconcile"}
                        or not before or _audit_playlist_items(event["items"]) != before[:50]):
                    raise RuntimeError("Invalid full playlist removal intent")
                valid = progress.advanced(before) if progress.removed else before == expected
                seen_slots.update(_playlist_slots(before))
            elif clearing and progress.removed and event["operation"] == "add":
                # Other removals may have emptied the playlist before our last batch.
                valid = not before
                clearing = False
            else:
                clearing = clearing and event["operation"] == "remove" and event["phase"] != "restore"
                valid = _same_owned_slots(before, expected)
            if pending or not valid:
                raise RuntimeError("Mutation evidence has an unresolved or inconsistent intent")
            pending = {**_normalize_playlist_evidence_event(event), "seq": event["seq"]}
        elif event.get("state") == "ack":
            try:
                _check_playlist_receipt(pending, _normalize_playlist_evidence_event(event), seen_slots)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            if pending.get("reconciliation_action") == "clear_for_refill":
                progress.record(_audit_playlist_items(pending["before_items"]))
            expected = _audit_playlist_items(event.get("after_items"))
            seen_slots.update(_playlist_slots(expected))
            pending = None
        else:
            raise RuntimeError("Invalid mutation evidence state")
    if pending:
        raise RuntimeError("Mutation was interrupted before a durable acknowledgement")
    return expected


_AUTOMATIC_RECOVERY = "Verified prior edits and stable playlist under the exclusive synchronization writer lock."


def retryable_playlist_items(run, now, progress=None):
    """Check only durable evidence. The writer must also verify the live playlist."""
    from hype_db.store import _assert_partial_publication_request

    payload = run.get("recovery_payload") or {}
    if (not run.get("evidence_complete") or not run.get("requested_count")
            or not isinstance(payload.get("events"), list)):
        raise PlaylistPublicationBlocked("Incomplete publication evidence")
    started = datetime.fromisoformat(run["started_at"])
    if started.tzinfo is None or started > now:
        raise PlaylistPublicationBlocked("Invalid publication start time")
    if run["status"] == "running" or not run.get("completed_at"):
        # The scheduled worker may run for 120 minutes. Never displace a recent writer.
        if now - started < timedelta(hours=3):
            raise PlaylistPublicationBlocked("Publication may still be running")
    claim = payload["claim"]
    if claim.get("role") != "publisher" and claim.get("attestation") != _AUTOMATIC_RECOVERY:
        raise PlaylistPublicationBlocked("Another recovery owns this publication")
    if run.get("identity_review_required") or _identity_review_required(run.get("differences", [])):
        raise PlaylistPublicationBlocked("Recording identity needs review")
    _assert_partial_publication_request(payload, run)
    return _recoverable_playlist_items(run, progress)


def _resume_previous_daily_update(ytmusic: YTMusic, pending: dict[str, Any]):
    """Close an interrupted publication without replaying its old request."""
    from hype_db import (claim_playlist_update_recovery, append_playlist_update_evidence,
                         finish_playlist_update, get_playlist_update_run)

    run_id, playlist_id = pending["update_run_id"], pending["playlist_id"]
    progress = _ClearProgress()
    expected = retryable_playlist_items(pending, datetime.now(timezone.utc), progress)
    payload = pending["recovery_payload"]
    snapshot = payload["snapshot"]

    def read():
        return get_existing_playlist_items(ytmusic, playlist_id, hidden_items=snapshot.get("hidden_items", []),
                                           include_unavailable="reset_deleted_ids" in snapshot)

    current = read()
    if not any(event["operation"] in {"remove", "add", "move", "move_batch"} for event in payload["events"]):
        # No edit was sent, so the original snapshot need not still be current.
        expected = current
    elif progress.removed and not _acknowledged_additions(payload):
        if not progress.advanced(current):
            raise PlaylistPublicationBlocked("Acknowledged removals are not reflected in the playlist")
        remaining = set(_playlist_slots(current))
        expected = [item for item in expected if item["setVideoId"] in remaining]
    if not _same_owned_slots(current, expected):
        raise PlaylistPublicationBlocked("Playlist slots differ from the acknowledged edits")
    if current != expected:
        comparison = _compare_playlist_items(ytmusic, [item["videoId"] for item in expected], current)
        if not comparison["matches"]:
            raise PlaylistPublicationBlocked("Changed recordings need review")
    time.sleep(2)
    if read() != current:
        raise PlaylistPublicationBlocked("Playlist changed during recovery")
    fresh = get_playlist_update_run(run_id, read_only=True)
    if fresh["state_fingerprint"] != pending["state_fingerprint"]:
        raise PlaylistPublicationBlocked("Publication evidence changed during recovery")
    attestation = _AUTOMATIC_RECOVERY
    claim = claim_playlist_update_recovery(
        run_id, expected_claim_token=pending['claim_token'],
        expected_state_fingerprint=pending['state_fingerprint'], expected_statuses=(pending['status'],),
        workers_quiescent=True, allow_reclaim=payload["claim"].get("attestation") == attestation,
        attestation=attestation,
    )
    if read() != current:
        raise PlaylistPublicationBlocked('Playlist changed after takeover; preserving pending recovery')
    evidence = append_playlist_update_evidence(
        run_id,
        {'phase':'reconcile', 'operation':'observe', 'state':'verified', 'items':current,
         'observation_complete':True, 'verification_matches':False,
         'reconciliation_action':'superseded_by_new_daily_sync', 'attestation':attestation},
        claim_token=claim['claim_token'], expected_state_fingerprint=claim['state_fingerprint'],
    )
    finish_playlist_update(
        run_id, status='verification_failed', actual_items=current,
        observation_complete=True, error=attestation + ' Original failure: ' + pending.get('error',''),
        differences=pending.get('differences', []), claim_token=claim['claim_token'],
        expected_statuses=(pending['status'],), expected_state_fingerprint=evidence['state_fingerprint'],
    )
    LOG.warning('Preserved previous failed publication %s; starting a new daily publication from %d observed items',
                run_id, len(current))
    return current


def update_ytmusic_playlist(ytmusic: YTMusic, playlist_id: str, video_ids: list[str], *,
                          description: str = '', dry_run: bool,
                          service: str = '', job_name: str = '', playlist_name: str = '',
                          match_started_at: str = '',
                          metadata_cache: dict[str, Any] | None = None) -> dict[str, Any]:
    from operations.validation import sync_run_lock
    with sync_run_lock() if not dry_run else nullcontext():
        return _publish_ytmusic_playlist(ytmusic, playlist_id, video_ids, description=description,
            dry_run=dry_run, service=service, job_name=job_name,
            playlist_name=playlist_name, metadata_cache=metadata_cache, match_started_at=match_started_at)


def _publish_ytmusic_playlist(
    ytmusic: YTMusic, playlist_id: str, video_ids: list[str], *, description: str = "", dry_run: bool,
    service: str = "", job_name: str = "", playlist_name: str = "", metadata_cache: dict[str, Any] | None = None,
    match_started_at: str = "",
) -> dict[str, Any]:
    """Publish with durable item ownership; never equate recovery with song identity."""
    if not video_ids or any(not isinstance(value, str) or not value.strip() for value in video_ids):
        raise ValueError("Playlist video IDs must be non-empty strings")
    if len(set(video_ids)) != len(video_ids):
        raise ValueError("Playlist video IDs must be unique")
    if dry_run:
        LOG.info("Dry run enabled. Skipping playlist metadata, item changes and audit writes.")
        return {'status':'dry_run', 'publication_mode':'full', 'requested_count':len(video_ids),
                'actual_count':None, 'excluded_items':[]}
    from hype_db.store import _decode_recovery_payload, _latest_partial_publication
    from hype_db import (
        append_playlist_update_evidence, finish_playlist_update, get_pending_playlist_recovery,
        get_playlist_update_run, record_playlist_update,
    )
    recovered = None
    try:
        pending = get_pending_playlist_recovery(playlist_id, service=service, job_name=job_name,
                                                match_started_at=match_started_at)
    except ValueError as exc:
        raise PlaylistPublicationBlocked(str(exc)) from exc
    if pending:
        if (pending["playlist_id"] != playlist_id or pending["job_name"] != job_name
                or pending["service"] != normalized_service(service)):
            raise PlaylistPublicationBlocked("Pending publication belongs to another task")
        try:
            recovered = _resume_previous_daily_update(ytmusic, pending)
        except Exception as exc:
            raise PlaylistPublicationBlocked(f"Cannot resume after {pending['update_run_id']}: {exc}") from exc
    try:
        existing, hidden, reset_deleted_ids = _playlist_baseline(ytmusic, playlist_id)
        if recovered is not None and existing != recovered:
            raise PlaylistPublicationBlocked("Playlist changed after recovery")
        rebuilding = reset_deleted_ids is not None
        policy = _hidden_policy(video_ids, hidden, reset_deleted_ids)
    except Exception as exc:
        raise PlaylistPublicationBlocked(f'Cannot observe the current playlist: {exc}; source data remains ready and publication is deferred') from exc
    _playlist_slots(existing)
    existing_ids = [item["videoId"] for item in existing]
    metadata_cache = metadata_cache if metadata_cache is not None else {}
    initial = ({"matches": False, "differences": []} if rebuilding else
               _compare_playlist_video_ids(ytmusic, policy.get("effective_video_ids", video_ids),
                                           existing_ids, metadata_cache=metadata_cache))

    # The audit must start with the items we will actually remove.
    verification_error = None
    metadata_missing = _metadata_unavailable(initial)
    if not metadata_missing and (not initial["matches"] or policy):
        try:
            current = get_existing_playlist_items(ytmusic, playlist_id, hidden_items=hidden, include_unavailable=True)
            if current != existing:
                if recovered is not None:
                    raise PlaylistPublicationBlocked("Playlist changed before the new publication")
                for position, (old, new) in enumerate(zip_longest(existing, current), 1):
                    if old != new:
                        field = "count"
                        if old and new:
                            field = "videoId" if old["videoId"] != new["videoId"] else "setVideoId"
                        LOG.warning("Playlist %s changed %s at position %d; checking full list for refill",
                                    playlist_id, field, position)
                        break
                latest, missing, deleted = _playlist_baseline(ytmusic, playlist_id)
                if missing:
                    raise RuntimeError("Cannot clear playlist without all removal slots")
                policy = _hidden_policy(video_ids, [], deleted)
                existing, hidden, reset_deleted_ids = latest, [], deleted or []
                existing_ids = [item["videoId"] for item in existing]
                rebuilding = True
                initial = {"matches": False, "differences": []}
        except Exception as exc:
            if recovered is not None:
                raise PlaylistPublicationBlocked(f"Cannot confirm recovered playlist: {exc}") from exc
            verification_error = exc

    claim_token = uuid.uuid4().hex
    run_id = record_playlist_update(
        playlist_id=playlist_id, service=service, job_name=job_name,
        requested_video_ids=video_ids, existing_video_ids=existing_ids,
        existing_items=existing, hidden_items=hidden, reset_deleted_ids=reset_deleted_ids,
        dry_run=False, claim_token=claim_token, match_started_at=match_started_at,
    )
    if not run_id:
        raise RuntimeError("Playlist audit returned no run ID; refusing external mutation")

    added_slots = {}

    def evidence(event: dict[str, Any]) -> dict[str, Any]:
        saved = append_playlist_update_evidence(run_id, event, claim_token=claim_token)
        if event["phase"] == "publish" and event["operation"] == "add" and event["state"] == "ack":
            added_slots.update((row["setVideoId"], row["videoId"]) for row in event["items"])
        return saved

    def finish(status: str, actual: list[dict[str, str]], comparison: dict[str, Any], error: str = "",
               *, observation_complete: bool = True) -> dict[str, Any]:
        run = finish_playlist_update(
            run_id, status=status, actual_video_ids=[item["videoId"] for item in actual],
            actual_items=actual, observation_complete=observation_complete,
            error=error, differences=comparison.get("differences", []), claim_token=claim_token,
        )
        partial = _latest_partial_publication(_decode_recovery_payload(run["recovery_payload_json"]))
        summary = {
            "update_run_id": run_id, "status": status, "publication_mode": "partial" if partial else "full",
            "requested_count": len(video_ids), "actual_count": len(actual) if observation_complete else None,
            "observation_complete": observation_complete, "excluded_items": partial["excluded_items"] if partial else [],
        }
        LOG.log(logging.WARNING if partial else logging.INFO, "Publication result: %s", json.dumps(summary, ensure_ascii=False))
        return summary

    def observe():
        try:
            return get_existing_playlist_items(ytmusic, playlist_id, hidden_items=hidden, include_unavailable=rebuilding), True
        except Exception as exc:
            LOG.error("Final playlist observation unavailable: %s", exc)
            return [], False

    if verification_error is not None:
        actual, complete = observe()
        finish("verification_failed", actual, initial, str(verification_error), observation_complete=complete)
        raise verification_error
    if metadata_missing:
        finish("verification_failed", existing, initial, "Substitution metadata unavailable; preserving the existing playlist")
        raise RuntimeError("Requested substitutions lack metadata; preserving the existing playlist")
    if policy:
        _record_observation(evidence, "publish", existing, observation_complete=True, verification_matches=False, **policy)
    metadata = {key: value for key, value in (("title", playlist_name), ("description", description)) if value}
    if metadata:
        try:
            ytmusic.edit_playlist(playlist_id, **metadata)
        except Exception as exc:
            LOG.warning("Failed to update playlist metadata: %s", exc)
    if initial["matches"]:
        LOG.info("Playlist already matches requested order; no item removal/addition.")
        if policy:
            _record_observation(evidence, "publish", existing, observation_complete=True, verification_matches=True, **policy)
        return finish("skipped_current", existing, initial)

    current = existing
    comparison: dict[str, Any] = {"matches": False, "differences": []}
    try:
        if rebuilding:
            _clear_for_refill(ytmusic, playlist_id, current, evidence, "publish")
            current = []
        expected_items, policy = _sync_playlist_contents(
            ytmusic, playlist_id, current, video_ids, evidence=evidence, phase="publish",
            metadata_cache=metadata_cache, allow_partial=True, policy=policy, hidden_items=hidden,
        )
        effective_ids = policy.get("effective_video_ids", video_ids)
        for attempt in range(3):
            actual = _read_edited_playlist(ytmusic, playlist_id, expected_items, hidden, rebuilding)
            if not _same_owned_slots(actual, expected_items):
                raise RuntimeError("Playlist item ownership/order differs from acknowledged additions")
            comparison = _compare_playlist_items(ytmusic, effective_ids, actual, metadata_cache)
            if comparison["matches"]:
                break
            if attempt < 2:
                time.sleep(2)

        if not comparison["matches"]:
            partial = _publish_without_unverified_substitutions(
                ytmusic, playlist_id, video_ids, actual, comparison, evidence=evidence, policy=policy,
                added_slots=added_slots, hidden_items=hidden,
            )
            if partial is None:
                raise RuntimeError("Playlist verification failed: " + json.dumps(comparison["differences"], ensure_ascii=False))
            actual, comparison, policy = partial
        if policy:
            _record_observation(evidence, "publish", actual, observation_complete=True, verification_matches=True, **policy)
            LOG.warning("Partial publication completed: playlist=%s run_id=%s requested=%d published=%d excluded=%s",
                        playlist_id, run_id, len(video_ids), len(actual), json.dumps(policy["excluded_items"], ensure_ascii=False))
        return finish("published", actual, comparison)
    except Exception as exc:
        failure = exc
        if isinstance(exc, PlaylistIdentityRejected):
            comparison, actual = exc.comparison, exc.actual
            for row in comparison["differences"]:
                if not row["accepted"]:
                    LOG.error("Rejected substitution: requested=%s actual=%s reason=%s",
                              row["expected_id"], row["actual_id"], _exclusion_reason(row))

    needs_review = _identity_review_required(comparison["differences"])
    if needs_review:
        # Persist the rejection BEFORE rollback: a crash after a restore ACK
        # must not turn the next run into an apparently harmless old snapshot.
        _record_observation(evidence, "publish", actual, verification_matches=False,
                            identity_review_required=True, differences=comparison["differences"])
    actual, complete = observe()
    # Never undo verified edits on a DB failure or replay an uncertain mutation.
    if rebuilding or comparison["matches"] or isinstance(failure, (PlaylistMutationUncertain, PlaylistObservationUnavailable)):
        finish("recovery_required", actual, comparison, str(failure), observation_complete=complete)
        raise failure

    def check_restore(expected, error):
        items = get_existing_playlist_items(ytmusic, playlist_id, expected_items=expected, hidden_items=hidden)
        if not _same_owned_slots(items, expected):
            raise RuntimeError(error)
        return items, _compare_playlist_items(ytmusic, existing_ids, items, metadata_cache)["matches"]

    try:
        run = get_playlist_update_run(run_id, read_only=True)
        expected = _recoverable_playlist_items(run)
        current, restored = check_restore(expected, "Current slots are not owned by this execution; refusing destructive restore")
        if not restored:
            expected, _ = _sync_playlist_contents(
                ytmusic, playlist_id, current, existing_ids, evidence=evidence,
                phase="restore", metadata_cache=metadata_cache, preferred_items=existing, hidden_items=hidden,
            )
            current, restored = check_restore(expected, "Restored item ownership/order differs from durable receipts")
            if not restored:
                raise RuntimeError("Restored playlist does not match the pre-update snapshot")
        _record_observation(evidence, "restore", current, restore_verified=True, identity_review_required=needs_review)
        finish("recovery_required" if needs_review else "restored", current, comparison, str(failure))
    except Exception as restore_exc:
        final, complete = observe()
        message = f"{failure}; restore failed: {restore_exc}"
        finish("recovery_required", final, comparison, message, observation_complete=complete)
        raise RuntimeError(message) from failure
    raise RuntimeError(f"{failure}; items restored" + ("; identity review required before republishing" if needs_review else ""))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def make_ytmusic(auth_file: str | None, client_id: str = "", client_secret: str = "", language: str = "en") -> YTMusic:
    yt = None
    if client_id or client_secret:
        if not client_id or not client_secret:
            raise SystemExit("Both YTMUSIC_OAUTH_CLIENT_ID and YTMUSIC_OAUTH_CLIENT_SECRET are required.")
        if OAuthCredentials is None:
            raise SystemExit("Installed ytmusicapi does not support OAuthCredentials.")
        yt = YTMusic(
            auth_file,
            language=language,
            oauth_credentials=OAuthCredentials(
                client_id=client_id,
                client_secret=client_secret,
            ),
        )
    else:
        yt = YTMusic(auth_file, language=language)

    yt._session.hooks["response"].append(_log_ytmusic_response)

    # Force headers based on language to ensure metadata matches the source chart
    if language == "ko":
        yt.headers.update({"Accept-Language": "ko-KR,ko;q=0.9,en-US,en;q=0.8"})
    else:
        yt.headers.update({"Accept-Language": "en-US,en;q=0.9"})
    return yt
