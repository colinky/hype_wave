from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import ssl
import tempfile
import unicodedata
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

LOG = logging.getLogger("hype_db")

KST = timezone(timedelta(hours=9))
MATCHED_STATUSES = {"matched", "cached_match", "proxy_matched", "manual_override"}
DEFAULT_HYPE_WEIGHTS = {"apple": 0.4, "melon_genz": 0.4, "ytmusic": 0.2}
__all__ = [
    "KST",
    "MATCHED_STATUSES",
    "DEFAULT_HYPE_WEIGHTS",
    "utc_now_iso",
    "kst_today",
    "sync_date",
    "normalize_text",
    "metadata_key",
    "compact_metadata_key",
    "strip_parens_from_title",
    "strip_content_rating_version_markers",
    "feature_signature",
    "has_feature_mismatch",
    "version_signature",
    "has_version_mismatch",
    "clean_track_title",
    "stable_uid",
    "row_dict",
    "normalized_service",
    "normalize_song_id",
    "dedupe_source_tracks",
    "infer_album_id",
    "job_frequency",
    "job_list_type",
    "job_service",
    "reference_period_for_date",
    "parse_crawl_date",
    "normalize_source_variant",
    "build_track_url",
    "hype_identity_key",
    "load_sync_config",
    "hype_inputs",
    "postgres_connect_config",
    "postgres_url",
    "postgres_connect_kwargs",
    "match_method_for_status",
    "playlist_job_mappings",
    "normalize_job_name",
    "legacy_to_job_name",
    "require_job_name",
]

def load_dotenv(path: str | Path) -> None:
    env_path = Path(path)
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def kst_today() -> str:
    return datetime.now(timezone.utc).astimezone(KST).strftime("%Y-%m-%d")


def sync_date() -> str:
    """UTC date fixed by the parent run; standalone crawlers use UTC today."""
    value = os.environ.get("HYPE_SYNC_DATE")
    if value is None:
        return datetime.now(timezone.utc).date().isoformat()
    try:
        if datetime.strptime(value, "%Y-%m-%d").date().isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("HYPE_SYNC_DATE must be a valid YYYY-MM-DD UTC date")


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        LOG.warning("Ignoring invalid integer env %s=%r; using %s", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        LOG.warning("Ignoring too-small integer env %s=%r; using %s", name, raw, default)
        return default
    return value


def _env_float(name: str, default: float, *, minimum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        LOG.warning("Ignoring invalid float env %s=%r; using %s", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        LOG.warning("Ignoring too-small float env %s=%r; using %s", name, raw, default)
        return default
    return value


def postgres_connect_config() -> dict[str, int | float]:
    return {
        "retries": _env_int("HYPE_PG_CONNECT_RETRIES", 5, minimum=1),
        "retry_delay": _env_float("HYPE_PG_CONNECT_RETRY_DELAY", 2.0, minimum=0.0),
        "connect_timeout": _env_int("HYPE_PG_CONNECT_TIMEOUT", 20, minimum=1),
    }


def postgres_url() -> str:
    url = os.environ.get("AIVEN_DB_URI", "").strip()
    if not url:
        raise ValueError("AIVEN_DB_URI is required")
    return url


_AIVEN_CA_FILES: dict[str, str] = {}


@atexit.register
def _cleanup_aiven_ca_files() -> None:
    # Registered before the cache's exit hook, so the CA outlives cache flushing.
    for path in _AIVEN_CA_FILES.values():
        Path(path).unlink(missing_ok=True)


def postgres_connect_kwargs(pg_url: str | None = None) -> dict[str, Any]:
    from psycopg2.extensions import parse_dsn

    url = postgres_url() if pg_url is None else pg_url
    try:
        params = parse_dsn(url)
    except Exception:
        raise ValueError("AIVEN_DB_URI is not a valid PostgreSQL connection URI") from None
    host = os.environ.get("AIVEN_DB_HOST", "").strip()
    if not host or params.get("host") != host or params.get("hostaddr"):
        raise ValueError("AIVEN_DB_HOST must match the single host in AIVEN_DB_URI")
    if params.get("sslmode") != "require":
        raise ValueError("AIVEN_DB_URI must retain sslmode=require")
    certificate = os.environ.get("AIVEN_DB_CA_CERTIFICATE", "").replace("\\n", "\n").strip()
    if not certificate:
        raise ValueError("AIVEN_DB_CA_CERTIFICATE must contain the PEM certificate")
    if certificate not in _AIVEN_CA_FILES:
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=certificate)
        except (ssl.SSLError, ValueError):
            raise ValueError("AIVEN_DB_CA_CERTIFICATE is not a valid PEM certificate") from None
        with tempfile.NamedTemporaryFile(mode="w", prefix="hype-aiven-ca-", suffix=".pem", delete=False) as f:
            f.write(certificate + "\n")
            _AIVEN_CA_FILES[certificate] = f.name
    return dict(host=host, sslrootcert=_AIVEN_CA_FILES[certificate],
                connect_timeout=postgres_connect_config()["connect_timeout"])


def normalize_text(value: str | None) -> str:
    return _clean_track_text(unicodedata.normalize("NFKC", value or "").lower())


def _clean_track_text(value: str) -> str:
    value = re.sub(r"\([^)]*(feat\.?|ft\.?)[^)]*\)", " ", value)
    value = re.sub(r"\[[^\]]*(feat\.?|ft\.?)[^\]]*\]", " ", value)
    value = re.sub(r"\b(feat\.?|ft\.?)\b.*$", " ", value)
    value = re.sub(r"\s*-\s*(ep|single)\b.*$", " ", value, flags=re.IGNORECASE)
    value = re.sub(
        r"[^0-9a-z가-힣\u1100-\u11ff\u3130-\u318f\ua960-\ua97f\ud7b0-\ud7ff"
        r"\u3040-\u30ff\u4e00-\u9fff]+",
        " ",
        value,
    )
    return re.sub(r"\s+", " ", value).strip()


def metadata_key(title: str | None, artist: str | None, album: str | None = "") -> str:
    return f"{normalize_text(title)}|{normalize_text(artist)}|{normalize_text(album)}"


def compact_metadata_key(title: str | None, artist: str | None) -> str:
    return f"{normalize_text(title)}|{normalize_text(artist)}"


def strip_parens_from_title(title: str | None) -> str:
    """Remove ALL parenthetical/bracketed groups from a title.

    Used as a last-resort fallback key so that chart entries with short titles
    can match canonical tracks whose full title includes production credits etc.

    Example:
      'KISS KISS KISS (Prod. by Hukky Shibaseki)' → 'KISS KISS KISS'
      '소문의 낙원 (Live)'                          → '소문의 낙원'   (also handled by clean_track_title)
    """
    stripped = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*", " ", (title or "")).strip()
    return stripped or (title or "")


_CONTENT_RATING_WORDS_RE = r"(?:explicit|clean|edited|censored|uncensored)"
_CONTENT_RATING_MARKER_RE = rf"{_CONTENT_RATING_WORDS_RE}(?:\s+(?:ver\.?|version|edition))?"
_CONTENT_RATING_VERSION_SUFFIX_RE = rf"{_CONTENT_RATING_WORDS_RE}\s+(?:ver\.?|version|edition)"


def strip_content_rating_version_markers(title: str | None) -> str:
    """Remove content-rating labels that do not identify a different recording."""
    text = unicodedata.normalize("NFKC", title or "")
    if not text:
        return ""
    marker = _CONTENT_RATING_MARKER_RE
    text = re.sub(rf"\s*[\(\[]\s*{marker}\s*[\)\]]", " ", text, flags=re.IGNORECASE)
    text = re.sub(rf"\s*[-–—]\s*{marker}\s*$", " ", text, flags=re.IGNORECASE)
    text = re.sub(rf"\s+{_CONTENT_RATING_VERSION_SUFFIX_RE}\.?\s*$", " ", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip() or (title or "")


def feature_signature(title: str | None) -> str:
    """Return normalized featuring-artist text from a title, if present."""
    text = title or ""
    patterns = [
        r"\((?:feat\.?|ft\.?|featuring)\s*([^)]+)\)",
        r"\[(?:feat\.?|ft\.?|featuring)\s*([^\]]+)\]",
        r"\b(?:feat\.?|ft\.?|featuring)\s+(.+)$",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            value = re.split(r"[\)\]\-_:|]", match.group(1))[0].strip()
            return normalize_text(value)
    return ""


def has_feature_mismatch(left: str | None, right: str | None) -> bool:
    return feature_signature(left) != feature_signature(right)


def version_signature(title: str | None) -> str:
    """Return a normalized recording/version marker such as remix, live, or acoustic."""
    text = strip_content_rating_version_markers(title).lower()
    text = re.sub(r"\b(?:feat\.?|ft\.?|featuring)\b.*", " ", text)
    suffix_chunks = re.findall(r"[\(\[]([^\)\]]+)[\)\]]", text)
    suffix_chunks.extend(re.findall(r"\s[-–—]\s(.+)$", text))
    chunks = suffix_chunks or [text]
    signatures: list[str] = []

    def add(value: str) -> None:
        if value and value not in signatures:
            signatures.append(value)

    for chunk in chunks:
        normalized = normalize_text(chunk)
        if not normalized:
            continue
        remaster_marker = bool(
            re.search(r"\b(?:re)?master(?:ed|ing)?\b|\bremaster\b|\banniversary\b|\bbonus track\b", normalized)
        )
        year_version_marker = bool(
            re.fullmatch(r"(?:19|20)\d{2}\s+(?:ver|version|edition|edit)", normalized)
        )
        if "remix" in normalized.split():
            remix_prefix = re.sub(r"\bremix\b.*$", "", normalized).strip()
            add(f"remix:{remix_prefix}" if remix_prefix else "remix")
        if re.search(r"\bacoustic\b", normalized):
            add("acoustic")
        if re.search(r"\blive\b|\blive ver\b|\blive version\b", normalized):
            add("live")
        if re.search(r"\binstrumental\b|\binst\b|\bkaraoke\b", normalized):
            add("instrumental")
        if re.search(r"\bsped up\b|\bslowed\b", normalized):
            add("speed")
        if re.search(r"\bcover\b|\barrange\b", normalized):
            add("cover")
        version_match = re.search(
            r"\b(japanese|jp|chinese|cn|english|eng|korean|kr)?\s*(?:ver|version|edition|edit)\b",
            normalized,
        )
        if version_match and not remaster_marker and not year_version_marker:
            locale = (version_match.group(1) or "").strip()
            add(f"version:{locale}" if locale else "version")
    return "|".join(signatures)


def has_version_mismatch(left: str | None, right: str | None) -> bool:
    return version_signature(left) != version_signature(right)


# Patterns that denote a performance/video variant of a track rather than the studio recording.
# These are stripped from the title when looking up a canonical counterpart.
_VARIANT_SUFFIX_RE = re.compile(
    r"[\(\[\s]*"
    r"(?:live|live\s+ver(?:sion)?|live\s+performance|acoustic|acoustic\s+ver(?:sion)?"
    r"|mv|m/v|music\s+video|official\s+video|official\s+mv|performance\s+video"
    r"|stage|stage\s+ver(?:sion)?|dance\s+ver(?:sion)?|visualizer)"
    r"[\)\]\s]*$",
    re.IGNORECASE,
)


def clean_track_title(title: str | None) -> str:
    """Strip performance/video variant suffixes to get the canonical studio title.

    Examples:
      '소문의 낙원 (Live)'  → '소문의 낙원'
      '갑자기 (MV)'        → '갑자기'
      'Song (Live Ver.)'   → 'Song'
    """
    cleaned = strip_content_rating_version_markers(title)
    cleaned = _VARIANT_SUFFIX_RE.sub("", cleaned).strip()
    return cleaned or (title or "")


def stable_uid(seed: str) -> str:
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]
    return f"trk_{digest}"


def row_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "keys"):
        return dict(value)
    return dict(vars(value))


def normalized_service(service: str | None) -> str:
    service = (service or "").strip().lower()
    if service.startswith("apple"):
        return "apple"
    if service.startswith("melon"):
        return "melon"
    if service.startswith("spotify"):
        return "spotify"
    if service in {"ytmusic", "youtube", "youtube_music"}:
        return "ytmusic"
    return service or "unknown"


def normalize_song_id(service: str, row: dict[str, Any]) -> str:
    service = normalized_service(service)
    song_id = str(row.get("song_id") or "").strip()
    if song_id:
        return song_id

    legacy_source_id = str(row.get("apple" + "_id") or "").strip()
    if service == "melon":
        if legacy_source_id.startswith("melon_"):
            return legacy_source_id.split("_", 1)[1]
        return legacy_source_id
    if service == "spotify":
        return "" if legacy_source_id.startswith("fallback:") else legacy_source_id
    if service == "apple":
        if legacy_source_id:
            return legacy_source_id
        track_url = str(row.get("url") or "").strip()
        match = re.search(r"[?&]i=(\d+)", track_url)
        return match.group(1) if match else ""
    return legacy_source_id


def dedupe_source_tracks(tracks: list[Any], service: str) -> list[Any]:
    """Return the first occurrence of each source recording without changing ranks."""
    seen: set[tuple[str, str]] = set()
    effective: list[Any] = []
    for track in tracks:
        row = row_dict(track)
        song_id = normalize_song_id(service, row)
        key = (
            ("id", song_id)
            if song_id
            else ("meta", metadata_key(row.get("title"), row.get("artist"), row.get("album")))
        )
        if key in seen:
            continue
        seen.add(key)
        effective.append(track)
    return effective


def infer_album_id(service: str, row: dict[str, Any]) -> str:
    service = normalized_service(service)
    album_id = str(row.get("album_id") or "").strip()
    if album_id:
        return album_id
    track_url = str(row.get("url") or "").strip()
    if service == "apple" and "/album/" in track_url:
        before_query = track_url.split("?", 1)[0]
        return before_query.rstrip("/").split("/")[-1]
    return ""


DAY_MAP = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}


def _job_settings(job_name, config_path=None):
    name = str(job_name or "").strip()
    for task in load_sync_config(config_path):
        if str(task.get("job_name") or "").strip() == name:
            return (
                str(task.get("frequency") or "").strip().lower() or "daily",
                str(task.get("list_type") or "").strip().lower() or "chart",
                str(task.get("service") or "").strip().lower(),
                task.get("schedule"),
            )
    return ("weekly" if "week" in name.lower() else "daily", "chart", "", None)


def job_frequency(job_name: str, config_path: str | Path | None = None) -> str:
    return _job_settings(job_name, config_path)[0]


def job_list_type(job_name: str, config_path: str | Path | None = None) -> str:
    return _job_settings(job_name, config_path)[1]


def job_service(job_name: str, config_path: str | Path | None = None) -> str:
    return _job_settings(job_name, config_path)[2]


def reference_period_for_date(job_name: str, chart_date: str, reference_period: str | None = None) -> str:
    frequency, list_type, service, schedule = _job_settings(job_name)
    if reference_period and re.fullmatch(r"\d{4}-(?:W\d{2}|\d{2}-\d{2})", str(reference_period).strip()):
        return str(reference_period).strip()
    date_value = parse_crawl_date(chart_date) or sync_date()
    try:
        dt = datetime.strptime(date_value, "%Y-%m-%d")
        if list_type == "playlist" and schedule:
            weekday = DAY_MAP.get(str(schedule).lower())
            if weekday is not None:
                return (dt - timedelta(days=(dt.weekday() - weekday) % 7)).strftime("%Y-%m-%d")
        if list_type == "chart" and frequency == "weekly":
            year, week, _ = dt.isocalendar()
            return f"{year}-W{week:02d}"
        if list_type == "chart" and frequency == "daily" and not reference_period and service == "apple":
            return (dt - timedelta(days=1)).strftime("%Y-%m-%d")
    except (ValueError, OverflowError) as exc:
        if list_type == "playlist" and schedule:
            LOG.warning("Failed to align playlist schedule date: %s", exc)
    return date_value


def parse_crawl_date(value: str | None) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    if re.match(r"\d{4}-\d{2}-\d{2}", value):
        return value[:10]
    match = re.search(r"(\d{8})T(\d{6})Z", value)
    if match:
        dt = datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%d")
    return value[:10] if len(value) >= 10 else ""


def normalize_source_variant(value: str | None = "") -> str:
    value = str(value or "").strip()
    return value or "default"


def build_track_url(service: str, song_id: str | None, album_id: str | None = "") -> str:
    service = normalized_service(service)
    song_id = str(song_id or "").strip()
    album_id = str(album_id or "").strip()
    if not song_id:
        return ""
    if service == "melon":
        return f"https://www.melon.com/song/detail.htm?songId={song_id}"
    if service == "spotify":
        return f"https://open.spotify.com/track/{song_id}"
    if service == "apple" and album_id:
        return f"https://music.apple.com/album/{album_id}?i={song_id}"
    return ""


def hype_identity_key(row: Any) -> str:
    """Return the aggregation key used by Hype reports.

    YouTube Music can resolve the same chart song to different video IDs across
    services. Hype output should still contain one entry per source song, while
    keeping true feature/version variants separate.
    """
    title = row["title"] or row["yt_title"] or ""
    artist = row["artist"] or row["yt_artist"] or ""
    title_key = normalize_text(clean_track_title(title))
    artist_key = normalize_text(artist)
    if not title_key or not artist_key:
        return f"video:{row['video_id']}"
    album = row["album"] or row["yt_album"] or ""
    versions = "|".join(
        dict.fromkeys(
            value
            for value in (version_signature(title), version_signature(album))
            if value
        )
    )
    return "|".join(
        (
            "meta",
            title_key,
            artist_key,
            feature_signature(title),
            versions,
        )
    )


def _sync_config_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "sync_config.json"


def load_sync_config(config_path: str | Path | None = None) -> list[dict[str, Any]]:
    path = Path(config_path) if config_path else _sync_config_path()
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def melon_dj_jobs():
    return {task["job_name"]: task for task in load_sync_config()
            if task.get("service") == "melon" and task.get("list_type") == "playlist"}


def hype_inputs(config_path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    config_list = load_sync_config(config_path)
    if not config_list:
        raise FileNotFoundError(
            "Configuration file 'sync_config.json' not found or empty. "
            "Please ensure config/sync_config.json exists."
        )
    for task in config_list:
        if not task.get("include_in_hype"):
            continue
        job_name = str(task.get("job_name") or "").strip()
        if not job_name:
            continue
        group = str(task.get("hype_group") or "").strip()
        value = task.get("hype_weight")
        weight = DEFAULT_HYPE_WEIGHTS.get(group, 1.0) if value in (None, "") else float(value)
        out[job_name] = {**task, "hype_group": group, "hype_weight": weight}
    if not out:
        raise ValueError(
            "No jobs found with 'include_in_hype': true in the configuration file!"
        )
    return out


def _move_playlist_slot(slots: list[str], slot: str, successor: str) -> None:
    """Move an owned slot before its successor, or to the end for an empty successor."""
    if slot not in slots or successor == slot or (successor and successor not in slots):
        raise ValueError("Move must reference distinct owned playlist slots")
    slots.remove(slot)
    slots.insert(slots.index(successor) if successor else len(slots), slot)


def match_method_for_status(status: str | None, query: str | None = "") -> tuple[str, str, bool]:
    status = (status or "").strip()
    query = (query or "").strip()
    if status == "manual_override":
        return "manual", "manual", False
    if status == "proxy_matched":
        return "proxy", "proxy", False
    if status == "cached_match":
        return "cache", "unknown", True
    if query == "db_cache":
        return "cache", "db", True
    if status in {"failed", "duplicate_skipped", "manual_blocked"}:
        return "failed", "none", False
    return "search", "search", False


def playlist_job_mappings(
    config_path: str | Path | None = None,
    *,
    include_config_playlist_names: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    by_job: dict[str, dict[str, Any]] = {}
    legacy_to_job: dict[str, str] = {}
    builtins = {
        "Apple-KR-Top-100": "KR-Top-100",
        "Apple-KR-Top-Songs": "KR-Top-Songs",
        "Apple-Seoul-Top-25": "Seoul-Top-25",
        "Apple-Busan-Top-25": "Busan-Top-25",
        "Melon-KR-Top-100-Daily": "Top-100-Daily",
        "Melon-KR-Top-100-Weekly": "Top-100-Weekly",
        "Melon-Gen-Z-Top-100-Daily": "Gen-Z-Daily",
        "Spotify-Hot-Hits-Korea": "Hot-Hits-Korea",
        "Spotify-Fresh-Indie-Korea": "Fresh-Indie-Korea",
        "Gen-10s-Top-100-Daily": "Gen-Z-Daily",
        "Gen-20s-Top-100-Daily": "Gen-Z-Daily",
    }
    for task in load_sync_config(config_path):
        job = str(task.get("job_name") or "").strip()
        if not job:
            continue
        by_job[job] = dict(task)
        legacy_to_job[job] = job
        legacy_playlist_name = str(task.get("playlist_name") or "").strip()
        if include_config_playlist_names and legacy_playlist_name:
            legacy_to_job[legacy_playlist_name] = job
    legacy_to_job.update(builtins)
    return by_job, legacy_to_job


def normalize_job_name(value: str | None, *, config_path: str | Path | None = None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    _, legacy_to_job = playlist_job_mappings(config_path)
    return legacy_to_job.get(raw, raw)


def legacy_to_job_name(value: str | None, *, config_path: str | Path | None = None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    _, legacy_to_job = playlist_job_mappings(config_path, include_config_playlist_names=True)
    return legacy_to_job.get(raw, raw)


def require_job_name(value: str | None) -> str:
    job_name = normalize_job_name(value)
    if not job_name:
        raise ValueError("job_name is required for DB persistence")
    return job_name
