#!/usr/bin/env python3
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from hype_db_common import postgres_url


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
"""
모든 동기화 작업을 순차적으로 실행하는 통합 스크립트입니다.
1. sync_config.json을 읽어 실행할 작업을 결정합니다.
2. 데이터베이스 캐시(Aiven/Supabase PostgreSQL 또는 SQLite) 연쇄 효과를 활용하여 동기화를 극대화합니다.
"""
LOG = logging.getLogger("sync_all")
DAY_MAP = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def schedule_window(task: dict, now: datetime | None = None) -> tuple[bool, str, datetime | None]:
    schedule = str(task.get("schedule") or "").strip()
    if not schedule:
        return True, "", None
    current = (now or utc_now()).astimezone(timezone.utc)
    schedule_wd = DAY_MAP.get(schedule.lower())
    if schedule_wd is None:
        return False, f"Unknown schedule day '{schedule}'.", None
    days_since = (current.weekday() - schedule_wd) % 7
    anchor = (current - timedelta(days=days_since)).replace(hour=0, minute=0, second=0, microsecond=0)
    if days_since == 0:
        return True, "", anchor
    current_day = current.strftime("%A")
    reason = f"Task schedule '{schedule}' does not match current UTC day '{current_day}'."
    return False, reason, anchor if days_since == 1 else None


def scheduled_task_completed(conn, task: dict, anchor: datetime) -> bool:
    """Only a verified source snapshot and its latest successful publication complete a cycle."""
    from hype_db_common import normalized_service, reference_period_for_date

    job_name = task.get("job_name") or task.get("name") or ""
    service = normalized_service(task.get("service") or task.get("type"))
    variant = "combined" if task.get("service") == "melon_gen" else "default"
    audit = conn.execute(
        """SELECT job_name, service, status, dry_run, completed_at, match_started_at, recovery_payload_json
           FROM playlist_update_runs WHERE playlist_id = ?
           ORDER BY started_at DESC, created_at DESC LIMIT 1""",
        (task.get("target_id") or "",),
    ).fetchone()
    if (not audit or audit["job_name"] != job_name
            or normalized_service(audit["service"]) != service
            or audit["status"] not in {"published", "skipped_current"}
            or audit["dry_run"] or not audit["completed_at"] or not audit["match_started_at"]):
        return False
    from hype_db_store import _latest_partial_publication
    if _latest_partial_publication(json.loads(audit['recovery_payload_json'] or '{}')):
        return False
    started_at = audit["match_started_at"]
    started = datetime.fromisoformat(started_at).astimezone(timezone.utc)
    if not anchor <= started < anchor + timedelta(days=7):
        return False
    run = conn.execute(
        """SELECT reference_period FROM match_runs
           WHERE service = ? AND job_name = ? AND source_variant = ? AND started_at = ?
           ORDER BY created_at DESC LIMIT 1""", (service, job_name, variant, started_at),
    ).fetchone()
    # Weekly charts describe the preceding week; playlists use their scheduled date.
    minimum_date = anchor - timedelta(days=1) if task.get("list_type") == "chart" else anchor
    minimum_period = reference_period_for_date(job_name, minimum_date.date().isoformat())
    return bool(run and run["reference_period"] >= minimum_period and data_snapshot_ready(
        conn, service=service, job_name=job_name, started_at=started_at, source_variant=variant,
    ))


def youtube_week_ready(conn, job, end, playlist_id=None):
    from hype_db_common import reference_period_for_date

    audit = conn.execute(
        """SELECT 1 FROM chart_source_audit WHERE service='ytmusic' AND job_name=?
           AND status='published' AND fetched_chart_period_end=? AND entry_count=100 LIMIT 1""",
        (job, end),
    ).fetchone()
    if not audit:
        return False
    period = reference_period_for_date(job, end)
    slots = conn.execute(
        """SELECT COUNT(*) AS total, MIN(rank_order) AS first, MAX(rank_order) AS last
           FROM playlist_order WHERE service='ytmusic' AND job_name=? AND source_variant='default'
           AND reference_period=?""", (job, period)).fetchone()
    if (slots["total"], slots["first"], slots["last"]) != (100, 1, 100):
        return False
    run = conn.execute(
        """SELECT started_at FROM match_runs WHERE service='ytmusic' AND job_name=?
           AND source_variant='default' AND reference_period=? AND status='completed'
           ORDER BY created_at DESC LIMIT 1""", (job, period),
    ).fetchone()
    if not run or not data_snapshot_ready(conn, service="ytmusic", job_name=job, started_at=run["started_at"]):
        return False
    if playlist_id is None:
        return True
    publication = conn.execute(
        """SELECT status, completed_at FROM playlist_update_runs WHERE playlist_id=? AND job_name=?
           AND service='ytmusic' AND match_started_at=? AND dry_run=0
           ORDER BY started_at DESC, created_at DESC LIMIT 1""", (playlist_id, job, run["started_at"]),
    ).fetchone()
    return bool(publication and publication["completed_at"] and publication["status"] in {"published", "skipped_current"})


def claim_youtube_retry(conn, job, anchor):
    from hype_db_common import reference_period_for_date

    end = (anchor.date() - timedelta(days=4)).isoformat()
    row = conn.execute(
        """INSERT INTO chart_source_audit (audit_id,service,job_name,expected_chart_period_start,
               expected_chart_period_end,expected_reference_period,status,entry_count,source,created_at)
           VALUES (?,'ytmusic',?,?,?,?,'retry_started',0,'scheduler',?)
           ON CONFLICT (audit_id) DO NOTHING RETURNING audit_id""",
        (f"tuesday:{job}:{end}", job, (anchor.date() - timedelta(days=10)).isoformat(), end,
         reference_period_for_date(job, end), utc_now().isoformat()),
    ).fetchone()
    conn.commit()
    return bool(row)


def start_youtube_retry(conn, job, anchor, weekly_only):
    if claim_youtube_retry(conn, job, anchor):
        return True
    end = (anchor.date() - timedelta(days=4)).isoformat()
    if not youtube_week_ready(conn, job, end):
        raise RuntimeError("Tuesday recovery already attempted; weekly data is still missing")
    if weekly_only:
        LOG.info("Manually retrying publication for the ready weekly chart")
    return weekly_only


def task_enabled(task, now: datetime | None = None, *, db_path: Path | None = None):
    # 1. Check basic enabled/disabled toggle
    value = task.get("enabled", True)
    if isinstance(value, str):
        is_enabled = value.strip().lower() in {"1", "true", "yes", "y", "on"}
    else:
        is_enabled = bool(value)
    
    if not is_enabled:
        return False

    ok, reason, anchor = schedule_window(task, now)
    if task.get("job_name") == "Weekly-Hot-100":
        if not anchor:
            LOG.info(reason)
            return False
        if db_path is None or not (postgres_url() or Path(db_path).exists()):
            return ok
        from hype_db import connect

        end = (anchor.date() - timedelta(days=4)).isoformat()
        with connect(db_path, read_only=True) as conn:
            return not youtube_week_ready(conn, task["job_name"], end, task.get("target_id"))

    if anchor is not None and db_path is not None:
        from hype_db import connect

        if postgres_url() or Path(db_path).exists():
            with connect(db_path, read_only=True) as conn:
                if scheduled_task_completed(conn, task, anchor):
                    LOG.info("Weekly task '%s' already completed for UTC cycle %s.",
                             task.get("job_name"), anchor.date())
                    return False
        if not ok:
            LOG.info("Catching up weekly task '%s' for UTC cycle %s.",
                     task.get("job_name"), anchor.date())
        return True
    if not ok:
        LOG.info(reason)
        return False

    return True


def failed_hype_inputs(tasks: list[dict], failed_tasks: list[str]) -> list[str]:
    inputs = {
        str(task.get("job_name") or "").strip()
        for task in tasks
        if task.get("include_in_hype")
    }
    return sorted(inputs.intersection(failed_tasks))


def data_snapshot_ready(conn, *, service: str, job_name: str, started_at: str,
                        source_variant: str = "default") -> bool:
    """Verify this execution's committed source/match snapshot, not an older run.

    Individual unmatched/blocked songs remain allowed, as in the crawler contract;
    every effective source must nevertheless have a final, accounted-for result.
    """
    from hype_db_common import normalized_service
    from hype_db_store import _validate_raw_tracks

    service = normalized_service(service)
    run = conn.execute(
        """SELECT * FROM match_runs WHERE service = ? AND job_name = ?
           AND source_variant = ? AND started_at = ?
           ORDER BY created_at DESC LIMIT 1""",
        (service, job_name, source_variant, started_at),
    ).fetchone()
    if not run or run["status"] != "completed" or not run["completed_at"]:
        return False
    raw = [dict(row) for row in conn.execute(
        """SELECT song_id, rank_order AS rank FROM playlist_order
           WHERE service = ? AND job_name = ? AND source_variant = ?
             AND reference_period = ? ORDER BY rank_order""",
        (service, job_name, source_variant, run["reference_period"]),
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
           WHERE run_id = ? AND service = ?""", (run["run_id"], service),
    ).fetchall()
    final_statuses = {"matched", "cached_match", "proxy_matched", "manual_override",
                      "failed", "manual_blocked", "duplicate_skipped"}
    if len(attempts) != len(effective) or any(a["status"] not in final_statuses for a in attempts):
        return False
    if {(a["song_id"], a["rank_order"]) for a in attempts} != set(effective.items()):
        return False
    matched = sum(bool(a["video_id"]) and a["status"] not in
                  {"failed", "manual_blocked", "duplicate_skipped"} for a in attempts)
    return (run["total_tracks"] == len(effective)
            and run["matched_tracks"] == matched
            and run["failed_tracks"] == len(effective) - matched)


def publication_result(conn, task: dict, started_at: str) -> dict | None:
    """Describe the verified actual publication separately from source completeness."""
    from hype_db_store import _latest_partial_publication
    row = conn.execute('''SELECT status,requested_count,recovery_payload_json
                          FROM playlist_update_runs WHERE playlist_id=? AND match_started_at=?
                          ORDER BY started_at DESC LIMIT 1''',
                       (task.get('target_id') or '', started_at)).fetchone()
    if not row or row['status'] not in {'published','skipped_current'}:
        return None
    payload = json.loads(row['recovery_payload_json'])
    partial = _latest_partial_publication(payload)
    actual = (payload.get('outcomes') or [{}])[-1].get('actual', [])
    excluded = list(partial.get('excluded_items', [])) if partial else []
    result = {'mode': 'partial' if partial else 'full', 'requested': row['requested_count'],
              'published': len(actual), 'excluded': excluded}
    if task.get('job_name') == 'Weekly-Hot-100':
        from youtube_weekly_playlist import HELD
        held = conn.execute(
            """SELECT a.rank_order AS position, a.song_id AS source_song_id, a.query AS reason
               FROM match_attempts a JOIN match_runs m ON a.run_id=m.run_id
               WHERE m.service='ytmusic' AND m.job_name=? AND m.started_at=? AND a.query=?
               ORDER BY a.rank_order""", (task['job_name'], started_at, HELD)).fetchall()
        result['source_count'] = conn.execute(
            """SELECT COUNT(*) FROM playlist_order p JOIN match_runs m
               USING(service,job_name,source_variant,reference_period)
               WHERE m.service='ytmusic' AND m.job_name=? AND m.started_at=?""",
            (task['job_name'], started_at)).fetchone()[0]
        if held:
            result['mode'] = 'partial'
            excluded.extend(dict(item) for item in held)
    return result


def classify_task_failure(conn, task: dict, started_at: str, *, returncode: int | None = None) -> str:
    """Identify the failure phase independently of source data eligibility."""
    from sync_validation import EXIT_PUBLICATION_BLOCKED

    if returncode == EXIT_PUBLICATION_BLOCKED:
        return "publish"
    job_name = task.get("job_name") or task.get("name") or ""
    service = str(task.get("service") or task.get("type") or "")
    if service == "hypex":
        from hype_moment import (
            EXIT_CALCULATION_FAILED, EXIT_HISTORY_EXPORT_FAILED, EXIT_PUBLICATION_FAILED,
        )
        return {
            EXIT_CALCULATION_FAILED: "calculation",
            EXIT_HISTORY_EXPORT_FAILED: "export",
            EXIT_PUBLICATION_FAILED: "publish",
        }.get(returncode, "task_or_unknown")
    audit = conn.execute(
        """SELECT status FROM playlist_update_runs WHERE job_name = ?
           AND playlist_id = ? AND match_started_at = ?
           ORDER BY started_at DESC LIMIT 1""",
        (job_name, task.get("target_id") or "", started_at),
    ).fetchone()
    if not audit or audit["status"] not in {
        "verification_failed", "mutation_failed", "restored", "recovery_required",
    }:
        return "task_or_unknown"
    return "publish"


def mark_history_ready() -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as stream:
            stream.write("history_ready=true\n")


def main():
    current_utc = utc_now()
    script_dir = Path(__file__).parent
    load_env_file(script_dir / ".env")
    load_env_file(script_dir / ".secrets" / ".env")

    config_path = script_dir / "sync_config.json"
    if not config_path.exists():
        LOG.error(f"sync_config.json not found at {config_path}!")
        sys.exit(1)

    # Pre-check worker scripts
    required_scripts = [
        "apple_music_to_ytmusic_crawl.py",
        "spotify_to_ytmusic_crawl.py",
        "melon_to_ytmusic_crawl.py",
        "melon_gen_to_ytmusic_crawl.py",
        "ytmusic_to_ytmusic_crawl.py",
        "hype_moment.py"
    ]
    for script in required_scripts:
        if not (script_dir / script).exists():
            LOG.error(f"Required script '{script}' not found in {script_dir}.")
            sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        tasks = json.load(f)
    weekly_only = os.environ.get("HYPE_WEEKLY_ONLY") == "true"
    if weekly_only:
        tasks = [task for task in tasks if task.get("job_name") == "Weekly-Hot-100"]

    yt_auth = os.environ.get("YTMUSIC_AUTH_FILE", ".secrets/browser.json")
    
    success_count = 0
    partial_tasks = []
    publication_rows = []
    skipped_count = 0
    failed_tasks = []
    publish_failed_tasks = []
    data_unready_tasks = []
    ready_task_count = 0
    history_blocked = False
    anchor_dates = {}
    expected_history_date = None
    task_env = os.environ.copy()
    task_env["HYPE_SYNC_PARENT_PID"] = str(os.getpid())
    task_env["HYPE_DEFER_HISTORY_EXPORT"] = "1"
    task_env["HYPE_SYNC_DATE"] = current_utc.date().isoformat()
    if postgres_url():
        try:
            from hype_db import connect

            with connect(script_dir / "hype_wave_data.db"):
                pass
            task_env["HYPE_SKIP_POSTGRES_INDEX_CHECK"] = "1"
            LOG.info("Verified PostgreSQL schema once before running child sync tasks.")
        except Exception as exc:
            LOG.error("Failed to verify PostgreSQL schema: %s", exc)
            sys.exit(1)
    



    for task in tasks:
        job_name = task.get("job_name") or task.get("name") or "Unknown-Job"
        playlist_name = task.get("playlist_name") or job_name
        task_type = str(task.get("service") or task.get("type", "")).strip().lower()
        source_urls = task.get("source_urls", [])
        target_id = task.get("target_id")

        try:
            enabled = task_enabled(task, current_utc, db_path=script_dir / "hype_wave_data.db")
        except Exception as exc:
            LOG.error("Cannot verify weekly task completion for '%s': %s", job_name, exc)
            failed_tasks.append(job_name)
            data_unready_tasks.append(job_name)
            continue
        if not enabled:
            LOG.info(f"Skipping task '{job_name}' (disabled or not due).")
            skipped_count += 1
            continue
        
        if target_id == "REPLACE_WITH_YOUR_YT_PLAYLIST_ID" or not target_id:
            LOG.warning(f"Skipping task '{job_name}': Target ID not configured.")
            skipped_count += 1
            continue

        if task_type == "hypex":
            blocked_by = failed_hype_inputs(tasks, data_unready_tasks)
            if blocked_by:
                LOG.error(
                    "Skipping Hype sync because upstream chart data is not ready: %s",
                    ", ".join(blocked_by),
                )
                skipped_count += 1
                continue
            try:
                from hype_db import connect, latest_hype_history_date

                if len(set(anchor_dates.values())) > 1:
                    raise RuntimeError(f"This execution's Apple anchor dates disagree: {anchor_dates}")
                expected_history_date = next(iter(anchor_dates.values()), None)
                if expected_history_date is None:
                    with connect(script_dir / "hype_wave_data.db", read_only=True) as conn:
                        expected_history_date = latest_hype_history_date(conn)
                if expected_history_date is None:
                    raise RuntimeError("No completed Apple anchor date for Hype calculation")
            except Exception as exc:
                LOG.error("Cannot determine intended Hype chart date: %s", exc)
                failed_tasks.append(job_name)
                history_blocked = True
                continue

        LOG.info(f"=== Starting Task: {job_name} ({task_type}) ===")
        
        entity_limit = task.get("entity_limit") or task.get("apple_chart_limit") or task.get("limit")
        cmd = [sys.executable]
        if task_type == "apple":
            cmd.append(str(script_dir / "apple_music_to_ytmusic_crawl.py"))
            cmd.extend(["--apple-playlist-urls"] + source_urls)
            if entity_limit:
                cmd.extend(["--apple-chart-limit", str(entity_limit)])
        elif task_type == "spotify":
            cmd.append(str(script_dir / "spotify_to_ytmusic_crawl.py"))
            cmd.extend(["--spotify-playlist-urls"] + source_urls)
            if entity_limit:
                cmd.extend(["--spotify-track-limit", str(entity_limit)])
            if "use_musicbrainz" in task:
                cmd.extend(["--use-musicbrainz", str(task["use_musicbrainz"]).lower()])
        elif task_type == "melon":
            cmd.append(str(script_dir / "melon_to_ytmusic_crawl.py"))
            cmd.extend(["--melon-urls"] + source_urls)
            if entity_limit:
                cmd.extend(["--track-limit", str(entity_limit)])
        elif task_type == "melon_gen":
            cmd.append(str(script_dir / "melon_gen_to_ytmusic_crawl.py"))
            gens = [str(item["gen"]) for item in source_urls if isinstance(item, dict) and "gen" in item]
            if gens:
                cmd.extend(["--melon-generation-gens"] + gens)
            if entity_limit:
                cmd.extend(["--track-limit", str(entity_limit)])
        elif task_type == "ytmusic":
            cmd.append(str(script_dir / "ytmusic_to_ytmusic_crawl.py"))
            if job_name == "Weekly-Hot-100":
                _, _, anchor = schedule_window(task, current_utc)
                cmd.extend(["--chart-period-end", (anchor.date() - timedelta(days=4)).isoformat()])
                if current_utc.weekday() == 1:
                    from hype_db import connect
                    try:
                        with connect(script_dir / "hype_wave_data.db") as conn:
                            if not start_youtube_retry(conn, job_name, anchor, weekly_only):
                                LOG.info("Tuesday publication retry already attempted; weekly source data is ready")
                                skipped_count += 1
                                continue
                    except Exception as exc:
                        LOG.error("Cannot start YouTube weekly recovery: %s", exc)
                        failed_tasks.append(job_name)
                        data_unready_tasks.append(job_name)
                        continue
            for url in source_urls:
                if "charts.youtube.com" in url:
                    cmd.extend(["--youtube-charts-url", url])
                else:
                    cmd.extend(["--source-playlist-url", url])
            if entity_limit:
                cmd.extend(["--track-limit", str(entity_limit)])
        elif task_type == "hypex":
            cmd.append(str(script_dir / "hype_moment.py"))
            cmd.extend(["--history-date", expected_history_date])
            if entity_limit:
                cmd.extend(["--limit", str(entity_limit)])
        else:
            LOG.error(f"Unknown task type: {task_type}")
            failed_tasks.append(job_name)
            data_unready_tasks.append(job_name)
            continue

        cmd.extend(["--yt-auth", yt_auth])
        cmd.extend(["--yt-playlist-id", target_id])
        cmd.extend(["--job-name", job_name])
        cmd.extend(["--playlist-name", playlist_name])
        
        if task.get("shuffle"):
            cmd.append("--shuffle")

        execution_started_at = datetime.now(timezone.utc).isoformat()
        child_env = {**task_env, "HYPE_MATCH_STARTED_AT": execution_started_at}
        data_ready = False
        failure_phase = ""
        returncode = 0
        publication = None
        try:
            LOG.debug(f"Running command: {' '.join(cmd)}")
            subprocess.run(cmd, check=True, env=child_env)
        except (subprocess.CalledProcessError, OSError) as exc:
            returncode = getattr(exc, "returncode", None)
            failure_phase = "task_or_unknown"
            LOG.error("Task '%s' failed with exit code %s: %s", job_name, returncode, exc)

        if task_type == "hypex":
            if failure_phase:
                failure_phase = classify_task_failure(None, task, execution_started_at, returncode=returncode)
            data_ready = not failure_phase or failure_phase in {"publish", "export"}
            if failure_phase and failure_phase != "publish":
                history_blocked = True
            if not failure_phase:
                from hype_db import connect
                try:
                    with connect(script_dir / 'hype_wave_data.db', read_only=True) as conn:
                        publication = publication_result(conn, task, execution_started_at)
                except Exception as exc:
                    failure_phase = 'publish'
                    LOG.error('Cannot verify publication result for %s: %s', job_name, exc)
        else:
            try:
                from hype_db import connect
                from hype_db_common import normalized_service

                with connect(script_dir / "hype_wave_data.db", read_only=True) as conn:
                    variant = "combined" if task_type == "melon_gen" else "default"
                    data_ready = data_snapshot_ready(
                        conn, service=task_type, job_name=job_name,
                        started_at=execution_started_at, source_variant=variant,
                    )
                    if data_ready and not failure_phase:
                        try:
                            publication = publication_result(conn, task, execution_started_at)
                        except Exception as exc:
                            failure_phase = 'publish'
                            LOG.error('Cannot verify publication result for %s: %s', job_name, exc)
                    if data_ready and task.get("include_in_hype") and task.get("hype_group") == "apple":
                        anchor = conn.execute(
                            """SELECT reference_period FROM match_runs
                               WHERE service = ? AND job_name = ? AND source_variant = ? AND started_at = ?
                               ORDER BY created_at DESC LIMIT 1""",
                            (normalized_service(task_type), job_name, variant, execution_started_at),
                        ).fetchone()
                        anchor_dates[job_name] = (
                            datetime.strptime(anchor["reference_period"], "%Y-%m-%d") + timedelta(days=1)
                        ).strftime("%Y-%m-%d")
                    if failure_phase:
                        try:
                            failure_phase = classify_task_failure(
                                conn, task, execution_started_at, returncode=returncode,
                            )
                        except Exception as exc:
                            LOG.error("Could not determine task failure phase: %s", exc)
            except Exception as exc:
                data_ready = False
                LOG.error("Could not verify task's committed snapshot: %s", exc)
        if not data_ready:
            data_unready_tasks.append(job_name)
            failure_phase = failure_phase or "data_validation"
        else:
            ready_task_count += 1
        if publication:
            publication_rows.append((job_name, publication))
        if not failure_phase and publication and publication['mode'] == 'partial':
            partial_tasks.append(job_name)
            LOG.warning('Partially published task: %s (source_data_ready=true requested=%d published=%d excluded=%s)',
                        job_name, publication['requested'], publication['published'], publication['excluded'])
            if os.environ.get('GITHUB_ACTIONS') == 'true':
                print(f"::warning title=Partial playlist publication::{job_name}: {publication['published']}/{publication.get('source_count', publication['requested'])} songs published", flush=True)
        elif not failure_phase:
            success_count += 1
            LOG.info("Successfully finished task: %s (data_ready=true)", job_name)
        elif failure_phase == "publish" and data_ready:
            publish_failed_tasks.append(job_name)
            LOG.error("Task '%s' publication failed; committed chart data is ready", job_name)
        else:
            failed_tasks.append(job_name)
            LOG.error("Task '%s': failure_phase=%s data_ready=%s", job_name, failure_phase, data_ready)

    LOG.info("=== Sync Summary ===")
    LOG.info(f"Total tasks: {len(tasks)}")
    LOG.info(f"Skipped: {skipped_count}")
    LOG.info(f"Successful: {success_count}")
    LOG.info('Partially published: %d (%s)', len(partial_tasks), ', '.join(partial_tasks))
    if os.environ.get('GITHUB_STEP_SUMMARY') and publication_rows:
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write('\n| Task | Publication | Source ranks | Requested | Published | Excluded |\n|---|---|---:|---:|---:|---:|\n')
            for name, result in publication_rows:
                stream.write(f"| {name} | {result['mode']} | {result.get('source_count', '')} | {result['requested']} | {result['published']} | {len(result['excluded'])} |\n")
    if ready_task_count and not history_blocked and not failed_hype_inputs(tasks, data_unready_tasks):
        try:
            from hype_db import connect, export_frontend_history, latest_hype_history_date, validate_frontend_history

            db_path = script_dir / "hype_wave_data.db"
            history_path = script_dir / "docs" / "api" / "history.json"
            if len(set(anchor_dates.values())) > 1:
                raise RuntimeError(f"This execution's Apple anchor dates disagree: {anchor_dates}")
            if expected_history_date is None:
                expected_history_date = next(iter(anchor_dates.values()), None)
            if expected_history_date is None:
                with connect(db_path, read_only=True) as conn:
                    expected_history_date = latest_hype_history_date(conn)
            if expected_history_date is None:
                raise RuntimeError("History export has no completed Apple anchor date")
            payload = export_frontend_history(db_path, history_path, expected_date=expected_history_date)
            validate_frontend_history(payload, expected_history_date)
            written_payload = json.loads(history_path.read_text(encoding="utf-8"))
            validate_frontend_history(written_payload, expected_history_date)
            if written_payload != payload:
                raise RuntimeError("Written history differs from the validated export")
            LOG.info("Exported frontend history once after all sync tasks.")
            mark_history_ready()
        except Exception as exc:
            LOG.error("Failed to export frontend history: %s", exc)
            sys.exit(1)
    if failed_tasks:
        LOG.error("Data/task failures: %s", ", ".join(failed_tasks))
    if publish_failed_tasks:
        LOG.error("Publication failures requiring retry: %s", ", ".join(publish_failed_tasks))
    if failed_tasks or publish_failed_tasks:
        sys.exit(1)
    
if __name__ == "__main__":
    from sync_validation import run_locked_cli
    raise SystemExit(run_locked_cli(main))
