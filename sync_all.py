#!/usr/bin/env python3
import base64
import binascii
import json
import logging
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from pathlib import Path
from hype_db.store import data_snapshot_ready
from hype_db.common import (
    DAY_MAP, _sync_config_path, load_dotenv as load_env_file, normalized_service, reference_period_for_date,
)
from operations.validation import EXIT_SOURCE_NOT_UPDATED


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
"""
모든 동기화 작업을 순차적으로 실행하는 통합 스크립트입니다.
1. config/sync_config.json을 읽어 실행할 작업을 결정합니다.
2. 데이터베이스 캐시(Aiven PostgreSQL) 연쇄 효과를 활용하여 동기화를 극대화합니다.
"""
ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("sync_all")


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


def _verified_publication(row) -> dict | None:
    """Use the same publication evidence for scheduling and reporting."""
    from hype_db.store import _latest_partial_publication, _verified_partial_items
    if not row or not row["completed_at"] or row["status"] not in {"published", "skipped_current"}:
        return None
    payload = json.loads(row['recovery_payload_json'])
    partial = _latest_partial_publication(payload)
    outcome = (payload.get("outcomes") or [{}])[-1]
    actual = outcome.get("actual", [])
    excluded = list(partial.get('excluded_items', [])) if partial else []
    if (outcome.get("observation_complete") is not True or not isinstance(actual, list) or not actual
            or len(actual) + len(excluded) != row["requested_count"]):
        return None
    if partial and not _verified_partial_items(partial, actual):
        return None
    return {'mode': 'partial' if partial else 'full', 'requested': row['requested_count'],
            'published': len(actual), 'excluded': excluded}


def scheduled_task_completed(conn, task: dict, anchor: datetime) -> bool:
    """Only a verified source snapshot and its latest successful publication complete a cycle."""
    job_name = task.get("job_name") or task.get("name") or ""
    service = normalized_service(task.get("service") or task.get("type"))
    variant = "combined" if task.get("service") == "melon_gen" else "default"
    audit = conn.execute(
        """SELECT job_name, service, status, dry_run, completed_at, match_started_at, requested_count, recovery_payload_json
           FROM playlist_update_runs WHERE playlist_id = %s
           ORDER BY started_at DESC, created_at DESC LIMIT 1""",
        (task.get("target_id") or "",),
    ).fetchone()
    if (not audit or audit["job_name"] != job_name
            or normalized_service(audit["service"]) != service
            or audit["dry_run"] or not audit["match_started_at"]):
        return False
    publication = _verified_publication(audit)
    if not publication or publication["mode"] == "partial":
        return False
    started_at = audit["match_started_at"]
    started = datetime.fromisoformat(started_at).astimezone(timezone.utc)
    if not anchor <= started < anchor + timedelta(days=7):
        return False
    run = conn.execute(
        """SELECT reference_period FROM match_runs
           WHERE service = %s AND job_name = %s AND source_variant = %s AND started_at = %s
           ORDER BY created_at DESC LIMIT 1""", (service, job_name, variant, started_at),
    ).fetchone()
    # Weekly charts describe the preceding week; playlists use their scheduled date.
    minimum_date = anchor - timedelta(days=1) if task.get("list_type") == "chart" else anchor
    minimum_period = reference_period_for_date(job_name, minimum_date.date().isoformat())
    return bool(run and run["reference_period"] >= minimum_period and data_snapshot_ready(
        conn, service=service, job_name=job_name, started_at=started_at, source_variant=variant,
    ))


def youtube_week_ready(conn, job, end, playlist_id=None):
    audit = conn.execute(
        """SELECT 1 FROM chart_source_audit WHERE service='ytmusic' AND job_name=%s
           AND status='published' AND fetched_chart_period_end=%s AND entry_count=100 LIMIT 1""",
        (job, end),
    ).fetchone()
    if not audit:
        return False
    period = reference_period_for_date(job, end)
    slots = conn.execute(
        """SELECT COUNT(*) AS total, MIN(rank_order) AS first, MAX(rank_order) AS last
           FROM playlist_order WHERE service='ytmusic' AND job_name=%s AND source_variant='default'
           AND reference_period=%s""", (job, period)).fetchone()
    if (slots["total"], slots["first"], slots["last"]) != (100, 1, 100):
        return False
    run = conn.execute(
        """SELECT started_at FROM match_runs WHERE service='ytmusic' AND job_name=%s
           AND source_variant='default' AND reference_period=%s AND status='completed'
           ORDER BY created_at DESC LIMIT 1""", (job, period),
    ).fetchone()
    if not run or not data_snapshot_ready(conn, service="ytmusic", job_name=job, started_at=run["started_at"]):
        return False
    if playlist_id is None:
        return True
    publication = conn.execute(
        """SELECT status, completed_at, requested_count, recovery_payload_json
           FROM playlist_update_runs WHERE playlist_id=%s AND job_name=%s
           AND service='ytmusic' AND match_started_at=%s AND dry_run=0
           ORDER BY started_at DESC, created_at DESC LIMIT 1""", (playlist_id, job, run["started_at"]),
    ).fetchone()
    return _verified_publication(publication) is not None


def claim_youtube_retry(conn, job, anchor):
    end = (anchor.date() - timedelta(days=4)).isoformat()
    row = conn.execute(
        """INSERT INTO chart_source_audit (audit_id,service,job_name,expected_chart_period_start,
               expected_chart_period_end,expected_reference_period,status,entry_count,source,created_at)
           VALUES (%s,'ytmusic',%s,%s,%s,%s,'retry_started',0,'scheduler',%s)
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


def task_enabled(task, now: datetime | None = None):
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
        from hype_db import connect

        end = (anchor.date() - timedelta(days=4)).isoformat()
        with connect(read_only=True) as conn:
            return not youtube_week_ready(conn, task["job_name"], end, task.get("target_id"))

    if anchor is not None:
        from hype_db import connect

        with connect(read_only=True) as conn:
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


def publication_result(conn, task: dict, started_at: str) -> dict | None:
    """Describe the verified actual publication separately from source completeness."""
    row = conn.execute('''SELECT job_name,status,completed_at,requested_count,recovery_payload_json
                          FROM playlist_update_runs WHERE playlist_id=%s AND match_started_at=%s
                            AND dry_run=0
                          ORDER BY started_at DESC, created_at DESC LIMIT 1''',
                       (task.get('target_id') or '', started_at)).fetchone()
    name = task.get("job_name") or task.get("name")
    result = _verified_publication(row)
    if not result or (name and row["job_name"] != name):
        return None
    weekly = name == "Weekly-Hot-100"
    if weekly or (task.get("service") == "melon" and task.get("list_type") == "playlist"):
        result["source_count"], result["matched"] = conn.execute(
            """SELECT COUNT(*), MAX(m.matched_tracks) FROM playlist_order p JOIN match_runs m
               USING(service,job_name,source_variant,reference_period)
               WHERE m.service=%s AND m.job_name=%s AND m.started_at=%s""",
            ("ytmusic" if weekly else "melon", name, started_at)).fetchone()
    if weekly:
        from collectors.youtube_weekly_playlist import HELD
        held = conn.execute(
            """SELECT a.rank_order AS position, a.song_id AS source_song_id, a.query AS reason
               FROM match_attempts a JOIN match_runs m ON a.run_id=m.run_id
               WHERE m.service='ytmusic' AND m.job_name=%s AND m.started_at=%s AND a.query=%s
               ORDER BY a.rank_order""", (task['job_name'], started_at, HELD)).fetchall()
        if held:
            result['mode'] = 'partial'
            result['excluded'].extend(dict(item) for item in held)
    return result


def classify_task_failure(conn, task: dict, started_at: str, *, returncode: int | None = None) -> str:
    """Identify the failure phase independently of source data eligibility."""
    from operations.validation import EXIT_PUBLICATION_BLOCKED, EXIT_SOURCE_VALIDATION_FAILED

    if returncode == EXIT_PUBLICATION_BLOCKED:
        return "publish"
    if returncode == EXIT_SOURCE_VALIDATION_FAILED:
        return "source_validation"
    job_name = task.get("job_name") or task.get("name") or ""
    service = str(task.get("service") or task.get("type") or "")
    if service == "hypex":
        from charts.hype_moment import (
            EXIT_CALCULATION_FAILED, EXIT_HISTORY_EXPORT_FAILED, EXIT_PUBLICATION_FAILED,
        )
        return {
            EXIT_CALCULATION_FAILED: "calculation",
            EXIT_HISTORY_EXPORT_FAILED: "export",
            EXIT_PUBLICATION_FAILED: "publish",
        }.get(returncode, "task_or_unknown")
    audit = conn.execute(
        """SELECT status FROM playlist_update_runs WHERE job_name = %s
           AND playlist_id = %s AND match_started_at = %s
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


WORKERS = {
    "apple": ("collectors.apple_music", "--apple-playlist-urls", "--apple-chart-limit"),
    "spotify": ("collectors.spotify", "--spotify-playlist-urls", "--spotify-track-limit"),
    "melon": ("collectors.melon", "--melon-urls", "--track-limit"),
    "melon_gen": ("collectors.melon", None, "--track-limit"),
    "ytmusic": ("collectors.youtube_music", None, "--track-limit"),
    "hypex": ("charts.hype_moment", None, "--limit"),
}


def _history_date(anchors, expected=None):
    from hype_db import connect, latest_hype_history_date

    if len(set(anchors.values())) > 1:
        raise RuntimeError(f"This execution's Apple anchor dates disagree: {anchors}")
    if expected is None:
        expected = next(iter(anchors.values()), None)
    if expected is None:
        with connect(read_only=True) as conn:
            expected = latest_hype_history_date(conn)
    return expected


def _command(service, task, name, auth, history_date, anchor):
    worker, url_flag, limit_flag = WORKERS[service]
    cmd = [sys.executable, "-m", worker]
    urls = task.get("source_urls", [])
    if url_flag:
        cmd.extend([url_flag, *urls])
    elif service == "melon_gen":
        gens = [str(item["gen"]) for item in urls if isinstance(item, dict) and "gen" in item]
        if gens:
            cmd.extend(["--melon-generation-gens", *gens])
    elif service == "ytmusic":
        if name == "Weekly-Hot-100":
            cmd.extend(["--chart-period-end", (anchor.date() - timedelta(days=4)).isoformat()])
        for url in urls:
            cmd.extend(["--youtube-charts-url" if "charts.youtube.com" in url else "--source-playlist-url", url])
    elif service == "hypex":
        cmd.extend(["--history-date", history_date])
    limit = task.get("entity_limit") or task.get("apple_chart_limit") or task.get("limit")
    if limit:
        cmd.extend([limit_flag, str(limit)])
    cmd.extend(["--yt-auth", auth, "--yt-playlist-id", task["target_id"],
                "--job-name", name, "--playlist-name", task.get("playlist_name") or name])
    if task.get("shuffle"):
        cmd.append("--shuffle")
    return cmd


def _run_task(cmd, env, task, name, service, anchors):
    """Return source readiness, failure phase and verified publication for this child only."""
    from hype_db import connect
    from hype_db.reports import _history_date_from_hype_anchor_reference

    started = datetime.now(timezone.utc).isoformat()
    code = 0
    try:
        LOG.debug("Running command: %s", " ".join(cmd))
        subprocess.run(cmd, check=True, cwd=ROOT, env={**env, "HYPE_MATCH_STARTED_AT": started})
    except (subprocess.CalledProcessError, OSError) as exc:
        code = getattr(exc, "returncode", None)
        if (code == EXIT_SOURCE_NOT_UPDATED and service == "melon"
                and task.get("list_type") == "playlist" and task.get("schedule")):
            return False, "waiting_source", None
        LOG.error("Task '%s' failed with exit code %s: %s", name, code, exc)
        if service == "hypex":
            phase = classify_task_failure(None, task, started, returncode=code)
            return phase in {"publish", "export"}, phase, None

    ready = service == "hypex"
    try:
        with connect(read_only=True) as conn:
            if service != "hypex":
                variant = "combined" if service == "melon_gen" else "default"
                snapshot = data_snapshot_ready(conn, service=service, job_name=name,
                                               started_at=started, source_variant=variant)
                if snapshot and task.get("include_in_hype") and task.get("hype_group") == "apple":
                    row = conn.execute(
                        """SELECT reference_period FROM match_runs
                           WHERE service = %s AND job_name = %s AND source_variant = %s AND started_at = %s
                           ORDER BY created_at DESC LIMIT 1""",
                        (normalized_service(service), name, variant, started),
                    ).fetchone()
                    anchors[name] = _history_date_from_hype_anchor_reference(row["reference_period"])
                ready = snapshot
            if code != 0:
                return ready, classify_task_failure(conn, task, started, returncode=code), None
            if not ready:
                return False, "data_validation", None
            result = publication_result(conn, task, started)
            return True, "" if result else "publish", result
    except Exception as exc:
        LOG.error("Cannot verify task '%s': %s", name, exc)
        phase = "task_or_unknown" if code != 0 else ("publish" if ready else "data_validation")
        return ready, phase, None


def _weekly_csv_file(value: str, now: datetime, directory: str, *, required: bool) -> Path | None:
    """Only admit the official filename for this Monday/Tuesday collection window."""
    from collectors.youtube_music import _weekly_csv_rows

    today = now.astimezone(timezone.utc).date()
    end = today - timedelta(days=today.weekday() + 4)
    expected = f"youtube-charts-top-songs-kr-weekly-{end:%Y%m%d}.csv"
    name, sep, encoded = value.strip().partition(":")
    if today.weekday() > 1 or name != expected:
        if required:
            raise ValueError(f"weekly_csv requires UTC Monday or Tuesday and the original file {expected}")
        if today.weekday() <= 1:
            LOG.info("Ignoring weekly CSV backup for a different period. Expected %s", expected)
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
        if not sep or not data:
            raise ValueError
        _weekly_csv_rows(data.decode("utf-8-sig"), end.isoformat(),
                         (end - timedelta(days=6)).isoformat(), end.isoformat())
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"Invalid weekly_csv for {expected}. Check Base64, UTF-8 and ranks 1–100") from exc
    # Never use an input-supplied path or pass the encoded file to child processes.
    path = Path(directory) / expected
    path.write_bytes(data)
    LOG.info("Verified weekly CSV %s with 100 source ranks", expected)
    return path


def main():
    current_utc = utc_now()
    load_env_file(ROOT / ".env")
    load_env_file(ROOT / ".secrets" / ".env")
    supplied = os.environ.pop("HYPE_WEEKLY_CSV", "")
    backup = os.environ.pop("HYPE_WEEKLY_CSV_BACKUP", "")
    if not (supplied or backup):
        return _sync_tasks(current_utc)
    with tempfile.TemporaryDirectory() as directory:
        path = _weekly_csv_file(supplied or backup, current_utc, directory, required=bool(supplied))
        return _sync_tasks(current_utc, path, manual_csv=bool(supplied))


def _sync_tasks(current_utc, weekly_csv=None, *, manual_csv=False):
    config_path = _sync_config_path()
    if not config_path.exists():
        LOG.error("Configuration file not found: %s", config_path)
        sys.exit(1)

    for module, _, _ in WORKERS.values():
        if find_spec(module) is None:
            LOG.error(f"Required worker module '{module}' not found.")
            sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        tasks = json.load(f)
    weekly_only = os.environ.get("HYPE_WEEKLY_ONLY") == "true"
    if weekly_only:
        tasks = [task for task in tasks if task.get("job_name") == "Weekly-Hot-100"]

    yt_auth = os.environ.get("YTMUSIC_AUTH_FILE", ".secrets/browser.json")

    partial_tasks = []
    waiting_tasks = []
    publication_rows = []
    skipped_count = 0
    failed_tasks = []
    publish_failed_tasks = []
    data_unready_tasks = []
    any_ready = False
    history_blocked = False
    anchor_dates = {}
    expected_history_date = None
    task_env = os.environ.copy()
    task_env["HYPE_SYNC_PARENT_PID"] = str(os.getpid())
    task_env["HYPE_DEFER_HISTORY_EXPORT"] = "1"
    task_env["HYPE_SYNC_DATE"] = current_utc.date().isoformat()
    try:
        from hype_db import connect

        with connect():
            pass
        LOG.info("Verified PostgreSQL schema once before running child sync tasks.")
    except Exception as exc:
        LOG.error("Failed to verify PostgreSQL schema: %s", exc)
        sys.exit(1)

    for task in tasks:
        job_name = task.get("job_name") or task.get("name") or "Unknown-Job"
        task_type = str(task.get("service") or task.get("type", "")).strip().lower()
        target_id = task.get("target_id")

        try:
            enabled = task_enabled(task, current_utc)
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
                expected_history_date = _history_date(anchor_dates)
                if expected_history_date is None:
                    raise RuntimeError("No completed Apple anchor date for Hype calculation")
            except Exception as exc:
                LOG.error("Cannot determine intended Hype chart date: %s", exc)
                failed_tasks.append(job_name)
                history_blocked = True
                continue

        LOG.info(f"=== Starting Task: {job_name} ({task_type}) ===")
        if task_type not in WORKERS:
            LOG.error(f"Unknown task type: {task_type}")
            failed_tasks.append(job_name)
            data_unready_tasks.append(job_name)
            continue
        anchor = None
        if task_type == "ytmusic" and job_name == "Weekly-Hot-100":
            _, _, anchor = schedule_window(task, current_utc)
            # A verified manual file can recover after Tuesday's single network retry.
            if current_utc.weekday() == 1 and not manual_csv:
                from hype_db import connect
                try:
                    with connect() as conn:
                        if not start_youtube_retry(conn, job_name, anchor, weekly_only):
                            LOG.info("Tuesday publication retry already attempted; weekly source data is ready")
                            skipped_count += 1
                            continue
                except Exception as exc:
                    LOG.error("Cannot start YouTube weekly recovery: %s", exc)
                    failed_tasks.append(job_name)
                    data_unready_tasks.append(job_name)
                    continue
        cmd = _command(task_type, task, job_name, yt_auth, expected_history_date, anchor)
        if job_name == "Weekly-Hot-100" and weekly_csv:
            cmd.extend(["--youtube-charts-csv", str(weekly_csv)])

        data_ready, failure_phase, publication = _run_task(
            cmd, task_env, task, job_name, task_type, anchor_dates)
        if failure_phase == "waiting_source":
            waiting_tasks.append(job_name)
            continue
        if task_type == "hypex" and failure_phase and failure_phase != "publish":
            history_blocked = True
        if not data_ready:
            data_unready_tasks.append(job_name)
        else:
            any_ready = True
        if publication:
            publication_rows.append((job_name, publication))
        if publication and publication["mode"] == "partial":
            partial_tasks.append(job_name)
            LOG.warning('Partially published task: %s (source_data_ready=true requested=%d published=%d excluded=%s)',
                        job_name, publication['requested'], publication['published'], publication['excluded'])
            if os.environ.get('GITHUB_ACTIONS') == 'true':
                print(f"::warning title=Partial playlist publication::{job_name}: {publication['published']}/{publication.get('source_count', publication['requested'])} songs published", flush=True)
        elif not failure_phase:
            LOG.info("Successfully finished task: %s (data_ready=true)", job_name)
        elif failure_phase == "publish" and data_ready:
            publish_failed_tasks.append(job_name)
            LOG.error("Task '%s' publication failed; committed chart data is ready", job_name)
        else:
            failed_tasks.append(job_name)
            LOG.error("Task '%s': failure_phase=%s data_ready=%s", job_name, failure_phase, data_ready)
            if job_name == "Weekly-Hot-100" and failure_phase == "source_validation":
                end = anchor.date() - timedelta(days=4)
                LOG.error("Retry with the official youtube-charts-top-songs-kr-weekly-%s.csv "
                          "using the weekly_csv workflow input (see README)", end.strftime("%Y%m%d"))

    LOG.info("=== Sync Summary ===")
    LOG.info(f"Total tasks: {len(tasks)}")
    LOG.info(f"Skipped: {skipped_count}")
    if waiting_tasks:
        LOG.info("Waiting for Melon updates: %s", ", ".join(waiting_tasks))
    LOG.info("Successful: %d", len(publication_rows) - len(partial_tasks))
    LOG.info('Partially published: %d (%s)', len(partial_tasks), ', '.join(partial_tasks))
    if os.environ.get('GITHUB_STEP_SUMMARY') and (publication_rows or waiting_tasks):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            if waiting_tasks:
                stream.write(f"\nWaiting for Melon updates ({current_utc.date()}), retry next sync: {', '.join(waiting_tasks)}\n")
            stream.write('\n| Task | Publication | Source slots | Matched | Requested | Published | Excluded |\n'
                         '|---|---|---:|---:|---:|---:|---:|\n')
            for name, result in publication_rows:
                stream.write(f"| {name} | {result['mode']} | {result.get('source_count', '')} | {result.get('matched', '')} "
                             f"| {result['requested']} | {result['published']} | {len(result['excluded'])} |\n")
    if any_ready and not history_blocked and not failed_hype_inputs(tasks, data_unready_tasks):
        try:
            from hype_db import export_frontend_history, validate_frontend_history

            history_path = ROOT / "docs" / "api" / "history.json"
            expected_history_date = _history_date(anchor_dates, expected_history_date)
            if expected_history_date is None:
                raise RuntimeError("History export has no completed Apple anchor date")
            payload = export_frontend_history(history_path, expected_date=expected_history_date)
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
    import argparse
    from operations.validation import run_locked_cli

    # Worker-only options such as --dry-run must never bypass the parent lock.
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--env-file", help="Load environment settings before starting the sync")
    parser.parse_args()
    raise SystemExit(run_locked_cli(main))
