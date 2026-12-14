from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from hype_db.common import (
    DAY_MAP,
    DEFAULT_HYPE_WEIGHTS,
    build_track_url,
    hype_identity_key,
    hype_inputs,
    melon_dj_jobs,
    normalized_service,
    reference_period_for_date,
)
from hype_db.schema import Database, connect
from charts.scoring import calculate_rank_score

LOG = logging.getLogger("hype_db")
__all__ = [
    "export_frontend_history",
    "latest_hype_history_date",
    "validate_frontend_history",
    "inflate_frontend_history",
    "compact_frontend_history",
    "prune_history",
    "fetch_hype_rows_for_dates",
    "hype_report_for_date",
    "build_hype_report_from_rows",
]


TRACK_METADATA_FIELDS = (
    "video_id",
    "title",
    "artist",
    "album",
    "yt_title",
    "yt_artist",
    "yt_album",
    "artwork_url",
    "apple_url",
    "melon_url",
    "spotify_url",
)
DAILY_RANKING_FIELDS = (
    "hype_rank",
    "hype_index",
    "apple_rank",
    "melon_rank",
    "melon_genz_rank",
    "ytmusic_rank",
)

_COMPLETED_SNAPSHOT_SQL = """
EXISTS (
    SELECT 1
    FROM match_runs mr
    WHERE mr.service = p.service
      AND mr.job_name = p.job_name
      AND mr.source_variant = p.source_variant
      AND mr.reference_period = p.reference_period
      AND mr.status = 'completed'
      AND mr.completed_at IS NOT NULL
)
"""


def _is_history_v2(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("schema_version") == 2
        and isinstance(payload.get("tracks"), dict)
        and isinstance(payload.get("rankings"), dict)
    )


def _looks_like_history_date(value: str) -> bool:
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value or "")))


def inflate_frontend_history(payload: Any) -> dict[str, list[dict[str, Any]]]:
    """Return the legacy in-memory shape: date -> list of complete song rows."""
    if not isinstance(payload, dict):
        return {}

    if not _is_history_v2(payload):
        return {
            date: [dict(item) for item in rows if isinstance(item, dict)]
            for date, rows in payload.items()
            if _looks_like_history_date(date) and isinstance(rows, list)
        }

    tracks, rankings = payload["tracks"], payload["rankings"]
    dates = payload.get("dates")
    history = {}
    for date in (dates if isinstance(dates, list) else rankings):
        if not _looks_like_history_date(date):
            continue
        daily = rankings.get(date)
        if not isinstance(daily, dict):
            continue
        rows = []
        for video_id, ranking in daily.items():
            if not isinstance(ranking, dict):
                continue
            metadata = tracks.get(video_id)
            row = dict(metadata) if isinstance(metadata, dict) else {}
            row.update(ranking)
            row["video_id"] = row.get("video_id") or video_id
            rows.append(row)
        rows.sort(key=lambda row: (row.get("hype_rank") or 9999, row.get("title") or "", row.get("video_id") or ""))
        history[date] = rows
    return history


def compact_frontend_history(
    history: dict[str, list[dict[str, Any]]],
    *,
    days: int = 31,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Normalize date-keyed complete rows into shared track metadata plus daily rankings."""
    dates = sorted(
        [date for date, rows in history.items() if _looks_like_history_date(date) and isinstance(rows, list)],
        reverse=True,
    )
    tracks: dict[str, dict[str, Any]] = {}
    rankings: dict[str, dict[str, dict[str, Any]]] = {}

    for date in dates:
        daily: dict[str, dict[str, Any]] = {}
        rows = (row for row in history[date] if isinstance(row, dict))
        for row in sorted(rows, key=lambda r: (r.get("hype_rank") or 9999, r.get("title") or "")):
            video_id = str(row.get("video_id") or "").strip()
            if not video_id:
                continue
            # Newer metadata wins. Older rows only fill empty fields.
            track = tracks.setdefault(video_id, {"video_id": video_id})
            for field in TRACK_METADATA_FIELDS:
                if row.get(field) not in (None, "") and track.get(field) in (None, ""):
                    track[field] = row[field]
            for field in TRACK_METADATA_FIELDS:
                track.setdefault(field, "")
            daily[video_id] = {field: row.get(field) for field in DAILY_RANKING_FIELDS}
        rankings[date] = daily

    return {
        "schema_version": 2,
        "generated_at": generated_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "days": days,
        "dates": dates,
        "tracks": tracks,
        "rankings": rankings,
    }


def _backup_legacy_history_file(path: Path, payload: Any) -> None:
    if not path.exists() or _is_history_v2(payload):
        return
    backup = path.with_name("history.v1.backup.json")
    if backup.exists():
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup = path.with_name(f"history.v1.backup.{stamp}.json")
    shutil.copy2(path, backup)
    LOG.info("Backed up legacy frontend history to %s", backup)


def _apple_history_anchor_jobs() -> list[str]:
    return [
        name for name, item in hype_inputs().items()
        if item.get("hype_group") == "apple"
    ] or ["KR-Top-100"]


def latest_hype_history_date(conn) -> str | None:
    """Resolve the latest completed Apple anchor, never the wall-clock date."""
    return _resolve_hype_history_date(conn, None)


def _resolve_hype_history_date(conn, requested: str | None) -> str | None:
    jobs = _apple_history_anchor_jobs()
    placeholders = ",".join("%s" for _ in jobs)
    period = _daily_reference_cutoff_for_history_date(requested) if requested else None
    condition = "p.reference_period = %s" if period else "p.reference_period LIKE '____-__-__'"
    rows = conn.execute(
        f"""SELECT p.job_name, MAX(p.reference_period) AS reference_period FROM playlist_order p
            WHERE p.job_name IN ({placeholders}) AND {condition} AND {_COMPLETED_SNAPSHOT_SQL}
            GROUP BY p.job_name""", [*jobs, period] if period else jobs,
    ).fetchall()
    missing = set(jobs) - {row["job_name"] for row in rows}
    if requested and missing:
        raise RuntimeError(
            f"Historical Hype date {requested} requires completed Apple snapshot {period}; "
            f"missing: {', '.join(sorted(missing))}"
        )
    if not rows:
        return None
    periods = {row["reference_period"] for row in rows}
    if missing or len(periods) != 1:
        raise RuntimeError("Completed Apple anchor jobs have missing or inconsistent reference periods")
    return _history_date_from_hype_anchor_reference(rows[0]["reference_period"])


def validate_frontend_history(payload: Any, expected_date: str, *, days: int = 31) -> None:
    """Reject an empty, stale or malformed intended chart before publication."""
    if (not _is_history_v2(payload) or type(payload.get("days")) is not int or payload["days"] != days
            or not isinstance(payload.get("generated_at"), str) or not payload["generated_at"].strip()):
        raise ValueError("History has an invalid schema or retention policy")
    dates = payload.get("dates")
    if (not isinstance(dates, list) or not dates or len(dates) > days
            or any(not isinstance(day, str) or not _looks_like_history_date(day) for day in dates)
            or dates != sorted(set(dates), reverse=True)
            or set(dates) != set(payload["rankings"]) or expected_date not in dates):
        raise ValueError(f"History does not contain the intended chart date {expected_date}")
    cutoff, newest = _history_window(dates[0], days)
    if any(not cutoff <= datetime.strptime(day, "%Y-%m-%d") <= newest for day in dates):
        raise ValueError("History exceeds its retention window")
    for day in dates:
        _validate_daily_ranking(payload["rankings"][day], payload["tracks"], day)


def _validate_daily_ranking(daily, tracks, expected_date):
    if not isinstance(daily, dict) or not daily:
        raise ValueError(f"History chart {expected_date} is empty")
    ranks = []
    for video_id, ranking in daily.items():
        track = tracks.get(video_id)
        if (not isinstance(video_id, str) or not video_id.strip()
                or not isinstance(track, dict) or track.get("video_id") != video_id
                or any(not isinstance(track.get(key), str) or not track[key].strip()
                       for key in ("title", "artist"))
                or not isinstance(ranking, dict)):
            raise ValueError(f"History chart {expected_date} has invalid track metadata")
        if ranking.keys() & TRACK_METADATA_FIELDS or not all(key in ranking for key in DAILY_RANKING_FIELDS):
            raise ValueError(f"History chart {expected_date} has invalid ranking fields")
        rank, score = ranking["hype_rank"], ranking["hype_index"]
        source_ranks = (ranking[key] for key in DAILY_RANKING_FIELDS[2:])
        if (type(rank) is not int or rank <= 0
                or type(score) not in (int, float) or not math.isfinite(score) or score < 0
                or any(value is not None and (type(value) is not int or value <= 0) for value in source_ranks)):
            raise ValueError(f"History chart {expected_date} has invalid scores or ranks")
        ranks.append(rank)
    if sorted(ranks) != list(range(1, len(ranks) + 1)):
        raise ValueError(f"History chart {expected_date} has duplicate or missing ranks")


def _validate_history_day(day, rows):
    payload = compact_frontend_history({day: rows})
    if len(payload["tracks"]) != len(rows):
        raise ValueError(f"History chart {day} has missing or duplicate videos")
    validate_frontend_history(payload, day)


def _read_history(path: Path, rebuild: bool):
    if not path.exists():
        return {}, {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        if not rebuild:
            raise
        payload = {}
    if rebuild:
        return payload, {}
    if _is_history_v2(payload):
        dates = payload.get("dates")
        if not isinstance(dates, list) or not dates:
            raise ValueError("Existing history is missing its dates")
        validate_frontend_history(payload, dates[0], days=payload.get("days"))
        return payload, inflate_frontend_history(payload)

    if not isinstance(payload, dict) or not payload:
        raise ValueError("Cannot extend an invalid history file")
    for day, rows in payload.items():
        if not isinstance(rows, list):
            raise ValueError("Cannot extend an invalid history file")
        _validate_history_day(day, rows)
    return payload, payload


def load_hype_chart(requested: str | None, *, dry_run: bool):
    with connect(read_only=dry_run) as conn:
        day = _resolve_hype_history_date(conn, requested)
        if not day:
            raise RuntimeError("No songs found to aggregate")
        report = hype_report_for_date(conn, day)
    _validate_history_day(day, report)
    return day, report


def export_frontend_history(
    output_path: str | Path,
    *,
    days: int = 31,
    full_rebuild: bool = False,
    expected_date: str | None = None,
) -> dict[str, Any]:
    out = Path(output_path)
    rebuild = full_rebuild or not out.exists()
    existing_payload, history = _read_history(out, rebuild)
    with connect(read_only=True) as conn:
        apple_playlists = _apple_history_anchor_jobs()
        placeholders = ",".join("%s" for _ in apple_playlists)
        limit = days if rebuild else 1
        date_rows = conn.execute(
            f"""SELECT DISTINCT p.reference_period FROM playlist_order p
                WHERE p.job_name IN ({placeholders}) AND p.reference_period LIKE '____-__-__'
                  AND {_COMPLETED_SNAPSHOT_SQL}
                ORDER BY p.reference_period DESC LIMIT %s""",
            (*apple_playlists, limit),
        ).fetchall()
        dates = [_history_date_from_hype_anchor_reference(row["reference_period"]) for row in date_rows]
        if not dates:
            raise RuntimeError("History export has no completed Apple anchor dates")
        latest = dates[0]
        if history and max(history) > latest:
            raise RuntimeError(f"Refusing to replace newer history with chart date {latest}")
        cutoff, _ = _history_window(latest, days)
        dates = [day for day in dates if day >= cutoff.date().isoformat()]
        intended_date = expected_date or latest
        if intended_date not in dates:
            raise RuntimeError(f"History export did not rebuild intended chart date {intended_date}")
        rows_by_date = fetch_hype_rows_for_dates(conn, dates)
    history = prune_history(history, reference_date=latest, days=days)
    for day in dates:
        report = build_hype_report_from_rows(rows_by_date[day])
        _validate_history_day(day, report)
        history[day] = report
    payload = compact_frontend_history(history, days=days)
    validate_frontend_history(payload, intended_date, days=days)
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=out.parent,
            prefix=f".{out.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        validate_frontend_history(
            json.loads(temporary_path.read_text(encoding="utf-8")), intended_date, days=days,
        )
        _backup_legacy_history_file(out, existing_payload)
        os.replace(temporary_path, out)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return payload


def _history_date_from_hype_anchor_reference(reference_period: str) -> str:
    return (datetime.strptime(reference_period, "%Y-%m-%d").date() + timedelta(days=1)).isoformat()


def _daily_reference_cutoff_for_history_date(history_date: str) -> str:
    return (datetime.strptime(history_date, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()


def _weekly_reference_cutoff_for_history_date(
    history_date: str, input_config: dict[str, dict[str, Any]],
) -> str:
    """Use the Thursday on or before the last scheduled collection, even across ISO years."""
    for job_name, item in input_config.items():
        if item.get("hype_group") != "ytmusic":
            continue
        chart_day = datetime.strptime(history_date, "%Y-%m-%d").date()
        schedule = str(item.get("schedule") or "").strip().lower()
        if schedule:
            chart_day -= timedelta(days=(chart_day.weekday() - DAY_MAP[schedule]) % 7)
        chart_day -= timedelta(days=(chart_day.weekday() - DAY_MAP["thursday"]) % 7)
        return reference_period_for_date(job_name, chart_day.isoformat())
    return history_date


def _history_window(latest, days):
    end = datetime.strptime(latest, "%Y-%m-%d")
    return end - timedelta(days=max(days - 1, 0)), end


def prune_history(
    history: dict[str, list[dict[str, Any]]],
    *,
    reference_date: str,
    days: int,
) -> dict[str, list[dict[str, Any]]]:
    try:
        cutoff, end = _history_window(reference_date, days)
    except (ValueError, OverflowError):
        return dict(sorted(history.items(), reverse=True))
    filtered = {}
    for day in sorted(history, reverse=True):
        try:
            current = datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            continue
        if cutoff <= current <= end:
            filtered[day] = history[day]
    return filtered


def fetch_hype_rows_for_dates(conn: Database, dates: list[str]) -> dict[str, list[Any]]:
    if not dates:
        return {}
    input_config = hype_inputs()
    values_sql = ", ".join("(%s, %s, %s)" for _ in dates)
    params = []
    for day in dates:
        params.extend((day, _daily_reference_cutoff_for_history_date(day),
                       _weekly_reference_cutoff_for_history_date(day, input_config)))
    rows = conn.execute(
        f"""
        WITH dates(chart_date, daily_cutoff, target_week) AS (
            VALUES {values_sql}
        ),
        effective AS (
            SELECT
                d.chart_date,
                p.service,
                p.job_name,
                p.source_variant,
                MAX(p.reference_period) AS eff_period
            FROM dates d
            JOIN playlist_order p
              ON ((p.reference_period NOT LIKE '%%-W%%' AND p.reference_period <= d.daily_cutoff)
                  OR (p.reference_period LIKE '%%-W%%' AND p.reference_period <= d.target_week))
             AND {_COMPLETED_SNAPSHOT_SQL}
            GROUP BY d.chart_date, p.service, p.job_name, p.source_variant
        )
        SELECT
            e.chart_date, ps.track_uid, p.service, p.job_name, p.source_variant,
            p.reference_period, p.song_id, tl.album_id, p.rank_order,
            t.canonical_yt_video_id AS video_id, t.yt_title, t.yt_artist, t.yt_album,
            COALESCE(NULLIF(tl.title_ko, ''), tl.title_en) AS title,
            COALESCE(NULLIF(tl.artist_ko, ''), tl.artist_en) AS artist,
            COALESCE(NULLIF(tl.album_ko, ''), tl.album_en) AS album,
            tl.artwork_url
        FROM playlist_order p
        JOIN effective e
          ON e.service = p.service
         AND e.job_name = p.job_name
         AND e.source_variant = p.source_variant
         AND p.reference_period = e.eff_period
        JOIN platform_song_ids ps
          ON ps.service = p.service
         AND ps.song_id = p.song_id
        JOIN tracks t ON t.track_uid = ps.track_uid
        LEFT JOIN track_list tl
            ON LOWER(tl.service) = LOWER(p.service)
           AND tl.song_id = p.song_id
        WHERE t.canonical_yt_video_id IS NOT NULL
          AND t.canonical_yt_video_id != ''
        ORDER BY e.chart_date, p.service, p.job_name, p.source_variant, p.rank_order, p.song_id
        """,
        tuple(params),
    ).fetchall()
    out: dict[str, list[Any]] = {date: [] for date in dates}
    for row in rows:
        out[row["chart_date"]].append(row)
    return out


def hype_report_for_date(
    conn: Database,
    chart_date: str,
) -> list[dict[str, Any]]:
    rows = fetch_hype_rows_for_dates(conn, [chart_date]).get(chart_date, [])
    return build_hype_report_from_rows(rows)


_SERVICE_PRIORITY = {"apple": 0, "melon": 1, "spotify": 2, "ytmusic": 3}


def _add_chart_result(item, row, service, config):
    job = str(row["job_name"] or "").strip()
    settings = config.get(job, {})
    group = settings.get("hype_group")
    weight = settings.get("hype_weight", 0.0)
    if not group and service == "melon" and job == "Gen-Z-Daily":
        group = "melon_genz"
        weight = DEFAULT_HYPE_WEIGHTS[group]

    url = build_track_url(service, row["song_id"], row["album_id"])
    if group == "apple":
        item["apple_url"] = url or item["apple_url"]
    elif group == "melon_genz":
        item["melon_url"] = url or item["melon_url"]
        if str(row["source_variant"]).strip() != "combined":
            return
    elif group != "ytmusic":
        if service == "melon" and job == "Top-100-Daily":
            item["melon_url"] = url or item["melon_url"]
            item["melon_rank"] = min(item["melon_rank"] or 9999, row["rank_order"])
        elif service == "spotify":
            item["spotify_url"] = url or item["spotify_url"]
        return

    # A group contributes once, even if several charts or slots match this song.
    rank = row["rank_order"]
    key = f"{group}_rank"
    item[key] = min(item[key] or 9999, rank)
    parts = item["_score_parts"]
    parts[group] = max(parts.get(group, 0.0), calculate_rank_score(rank) * weight)


def build_hype_report_from_rows(
    rows: Iterable[Any],
) -> list[dict[str, Any]]:
    input_config = hype_inputs()
    # A DJ position must not select a chart song's display metadata or video.
    excluded = melon_dj_jobs().keys() - input_config.keys()
    grouped = {}
    group_by_video = {}
    group_by_identity = {}
    for row in rows:
        if row["job_name"] in excluded:
            continue
        identity = hype_identity_key(row)
        video_id = row["video_id"] or ""
        uid = group_by_video.get(video_id) or group_by_identity.get(identity) or identity
        group_by_identity.setdefault(identity, uid)
        if video_id:
            group_by_video.setdefault(video_id, uid)
        if uid not in grouped:
            grouped[uid] = {
                **dict.fromkeys(TRACK_METADATA_FIELDS, ""),
                "video_id": row["video_id"],
                "yt_title": row["yt_title"] or "",
                "yt_artist": row["yt_artist"] or "",
                "yt_album": row["yt_album"] or "",
                **dict.fromkeys(DAILY_RANKING_FIELDS[2:]),
                "_score_parts": {}, "_best": (9999, 9999), "_artwork": {},
            }
        item = grouped[uid]
        service = normalized_service(row["service"])
        _add_chart_result(item, row, service, input_config)

        # Display text follows the best rank. Artwork prefers the first image per service.
        if row["artwork_url"]:
            item["_artwork"].setdefault(service, row["artwork_url"])
        rank = row["rank_order"]
        priority = (rank, _SERVICE_PRIORITY.get(service, 4))
        if rank and (not item["title"] or priority < item["_best"]):
            item["_best"] = priority
            for key in ("video_id", "yt_title", "yt_artist", "yt_album", "title", "artist", "album", "artwork_url"):
                item[key] = row[key] or item[key]

    report = []
    for item in grouped.values():
        score = sum(item.pop("_score_parts").values())
        if score <= 0:
            continue
        item.pop("_best")
        artwork = item.pop("_artwork")
        item["artwork_url"] = next((artwork[s] for s in _SERVICE_PRIORITY if s in artwork), item["artwork_url"])
        for field in ("title", "artist", "album"):
            item[field] = item[field] or item[f"yt_{field}"]
        for field in DAILY_RANKING_FIELDS[2:]:
            if item[field] == 9999:
                item[field] = None
        item["hype_index"] = round(score, 2)
        report.append(item)

    report.sort(key=lambda row: (
        -row["hype_index"], row["apple_rank"] or 9999, row["melon_genz_rank"] or 9999,
        row["melon_rank"] or 9999, row["ytmusic_rank"] or 9999, row["title"], row["video_id"] or "",
    ))
    report = report[:200]
    for index, row in enumerate(report, 1):
        row["hype_rank"] = index
    return report
