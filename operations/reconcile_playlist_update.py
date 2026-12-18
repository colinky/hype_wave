"""Explicit, scoped playlist recovery. Observation-only unless --apply is supplied.

Stop scheduled/manual workers before applying. A database claim prevents stale
writers from committing further intents; it cannot cancel an in-flight API call.
Only playlist items/order are recovered, not title or description.
"""
from __future__ import annotations

import argparse
import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from hype_db.store import _assert_partial_publication_request, _legacy_tail_events, _legacy_tail_slots
from playlists.sync import (
    _ARTIST_EXCLUSIONS,
    _ClearProgress,
    _acknowledged_additions,
    _send_playlist_edit,
    _audit_playlist_items,
    _clear_for_refill,
    _compare_playlist_video_ids,
    _hidden_policy,
    _identity_review_required,
    _exclusion_reason,
    _exclude_substitutions,
    _record_observation,
    _recoverable_playlist_items,
    _replace_playlist_contents,
    _same_owned_slots,
    _sync_playlist_contents,
    bilingual_cache_read_only,
    get_existing_playlist_items,
    make_ytmusic,
)


def _review_rejections(ytmusic, run, events, restored):
    reviews = [e for e in events if e.get("identity_review_required")]
    differences = next((e["differences"] for e in reversed(reviews) if e.get("differences")),
                       run.get("differences", []))
    required = bool(reviews or run.get("identity_review_required") or _identity_review_required(differences))
    checks = []
    if required and restored:
        checks = [_compare_playlist_video_ids(ytmusic, [row["expected_id"]], [row["actual_id"]])
                  for row in differences if _identity_review_required([row])]
        required = not checks or not all(check["matches"] for check in checks)
    return required, checks


def reconcile_playlist_update(
    ytmusic: Any, run_id: str, playlist_id: str, *,
    apply: bool = False, workers_quiescent: bool = False, reclaim_recovery: bool = False,
    append_missing_last: bool = False,
) -> dict[str, Any]:
    from hype_db import get_playlist_update_run

    run = get_playlist_update_run(run_id, read_only=True)
    if not run or run.get("playlist_id") != playlist_id:
        raise ValueError("Requested run and playlist do not identify the same audit")
    requested = run.get("requested_video_ids", [])
    existing = run.get("existing_video_ids", [])
    if (len(requested) != run.get("requested_count") or not requested
            or len(existing) != run.get("existing_count")):
        raise RuntimeError("Audit snapshots are incomplete; refusing reconciliation")
    original_requested = list(requested)
    payload = run.get("recovery_payload") or {}
    hidden = payload.get("snapshot", {}).get("hidden_items", [])
    reset_ids = payload.get("snapshot", {}).get("reset_deleted_ids")
    rebuilding = reset_ids is not None
    if run.get("publication_mode") == "partial":
        _assert_partial_publication_request(payload, run)
        partial_policy = {key: run[key] for key in ("publication_mode", "effective_video_ids", "excluded_items")}
    else:
        partial_policy = _hidden_policy(requested, hidden, reset_ids)
    requested = partial_policy.get("effective_video_ids", requested)
    ownership_error = "Ownership or identity evidence is insufficient"
    progress = _ClearProgress()
    try:
        expected_current = _recoverable_playlist_items(run, progress)
    except (ValueError, KeyError, RuntimeError) as exc:
        expected_current, ownership_error = None, str(exc)
    current = _audit_playlist_items(get_existing_playlist_items(
        ytmusic, playlist_id, expected_items=expected_current, hidden_items=hidden, include_unavailable=rebuilding))
    # A worker can stop after the add ACK but before recording the substituted song.
    added = _acknowledged_additions(payload)
    events = payload.get("events", [])
    mutations = [e for e in events if e.get("operation") in {"add", "remove", "move", "move_batch"}]
    unstarted = rebuilding and expected_current is not None and not mutations
    continuing_clear = bool(progress.removed) and all(e["operation"] == "remove" for e in mutations)
    owned = expected_current is not None and (
        progress.advanced(current) if continuing_clear else _same_owned_slots(current, expected_current)
    )
    new_exclusions = []
    if owned:
        for item in current:
            video, actual = added.get(item["setVideoId"]), item["videoId"]
            if video == actual or video not in requested:
                continue
            difference = _compare_playlist_video_ids(ytmusic, [video], [actual])["differences"][0]
            if _exclusion_reason(difference) in _ARTIST_EXCLUSIONS:
                new_exclusions.append(difference)
    if new_exclusions:
        partial_policy = _exclude_substitutions(original_requested, partial_policy, new_exclusions)
        requested = partial_policy["effective_video_ids"]
    excluded = partial_policy.get("excluded_items", [])
    actual_ids = [item["videoId"] for item in current]
    requested_comparison = _compare_playlist_video_ids(ytmusic, requested, actual_ids)
    existing_comparison = _compare_playlist_video_ids(ytmusic, existing, actual_ids)
    tail = _legacy_tail_events(payload)
    tail_attempted = bool(tail)
    acknowledged_intents = {event.get("intent_seq") for event in mutations if event.get("state") == "ack"}
    unresolved_mutation = any(
        event.get("state") == "ambiguous"
        or (event.get("state") == "intent" and event.get("seq") not in acknowledged_intents)
        for event in mutations
    )
    review_required, review_checks = _review_rejections(
        ytmusic, run, events, existing_comparison["matches"] and not requested_comparison["matches"],
    )
    last = mutations[-1] if mutations else {}
    owned_ids = [item["videoId"] for item in expected_current] if owned else []
    # A legacy claim covers only the verified prefix and the one acknowledged tail.
    tail_slots = _legacy_tail_slots(tail)
    tail_owned = len(tail_slots) == len(requested) and tail_slots == [item["setVideoId"] for item in current]
    added_prefix = (owned_ids and owned_ids == requested[:len(owned_ids)]
                    and last.get("phase") == "publish" and last["operation"] == "add" and last["state"] == "ack")
    newly_observed_rejection = bool(added_prefix or tail_owned) and _identity_review_required(requested_comparison["differences"])
    review_required = review_required or newly_observed_rejection

    action, reason = "blocked", ownership_error
    prefix_comparison = None
    guarded = rebuilding or bool(hidden) or any(row["reason"] in _ARTIST_EXCLUSIONS for row in excluded)
    excluded_videos = {row["requested_video_id"]: row["actual_video_id"] for row in excluded}
    rejected_items = [item for item in current if added.get(item["setVideoId"]) in excluded_videos]
    refilling = any(event.get("operation") == "add" and event.get("state") == "ack" for event in mutations)
    if unstarted and current != expected_current:
        action, reason = "supersede_unstarted", "Playlist changed before the first removal"
    elif tail_attempted and unresolved_mutation:
        reason = "An unresolved mutation cannot verify the legacy tail append"
    elif tail_attempted and not tail_owned:
        reason = "Legacy tail slots differ from the acknowledged append"
    elif (guarded or partial_policy) and (unresolved_mutation or not owned):
        reason = "Pending edits or changed playlist slots prevent verified recovery"
    elif any(item["videoId"] != excluded_videos[added[item["setVideoId"]]] for item in rejected_items):
        reason = "Excluded video changed after verification"
    elif requested_comparison["matches"] and not (guarded and rejected_items) and (not rebuilding or refilling):
        action, reason = "finalize_requested", "Current playlist verifies against the original request"
        review_required = False  # Fresh requested-state proof resolves the old rejection, not its history.
    elif guarded and not review_required and not any(event.get("phase") == "restore" for event in mutations):
        action, reason = "resume_requested", "Resume the verified visible target from acknowledged slots"
    elif rebuilding:
        reason = "Rebuilt playlist needs verified recording identity before the refill can resume"
    elif unresolved_mutation and existing_comparison["matches"]:
        reason = "An unresolved mutation may still take effect; matching the old snapshot cannot finalize recovery"
    elif append_missing_last:
        if run.get("evidence_version") != 0:
            reason = "Append-last recovery is limited to an explicitly scoped legacy audit"
        elif tail_attempted:
            reason = "A tail append was already attempted; do not retry an unresolved provider operation"
        elif len(requested) < 2 or len(current) != len(requested) - 1 or len(set(requested)) != len(requested):
            reason = "Append-last requires exactly one missing trailing item from a unique original request"
        else:
            prefix_comparison = _compare_playlist_video_ids(ytmusic, requested[:-1], actual_ids)
            if prefix_comparison["matches"]:
                action, reason = "append_missing_last", "Verified complete prefix; append only the one requested tail item"
            else:
                reason = "Current playlist is not the verified original request prefix; no append is permitted"
    elif existing_comparison["matches"] and not review_required:
        action, reason = "finalize_restored", "Current playlist verifies against the original item snapshot"
    elif review_required and existing_comparison["matches"]:
        reason = "Items may be restored, but rejected substitution still requires identity review"
    elif owned and len(set(existing)) != len(existing):
        reason = "Cannot reconstruct duplicate original IDs without an exact original snapshot"
    elif owned:
        action, reason = "restore_owned_items", "Complete durable receipts cover the current slots"
    report = {
        "update_run_id": run_id, "playlist_id": playlist_id, "status": run["status"],
        "action": action, "reason": reason, "applied": False,
        "requested_comparison": requested_comparison, "existing_comparison": existing_comparison,
        "prefix_comparison": prefix_comparison,
        "identity_review_required": review_required, "review_checks": review_checks,
        "actual_items": current, "item_mutations": 0,
        "publication_mode": "partial" if partial_policy else "full",
        "original_requested_count": len(original_requested), "effective_count": len(requested),
    }
    if not apply:
        return report
    if not workers_quiescent:
        raise RuntimeError("Applying reconciliation requires confirmation that all playlist workers are stopped")
    if run["status"] not in {"running", "mutation_failed", "recovery_required"}:
        raise RuntimeError("Audit is no longer pending; no reconciliation is necessary")
    if action == "blocked":
        raise RuntimeError(reason)

    from hype_db import (
        append_playlist_update_evidence, claim_playlist_update_recovery, finish_playlist_update,
    )
    claimed = claim_playlist_update_recovery(
        run_id, expected_statuses=(run["status"],),
        expected_claim_token=run.get("claim_token") or "",
        expected_state_fingerprint=run.get("state_fingerprint") or "",
        workers_quiescent=workers_quiescent,
        attestation="Operator confirmed all scheduled/manual playlist workers are stopped",
        allow_reclaim=reclaim_recovery,
        append_missing_last=action == "append_missing_last",
    )
    token = claimed["claim_token"]
    fingerprint = claimed.get("state_fingerprint") or ""

    def evidence(event):
        nonlocal fingerprint
        stored = append_playlist_update_evidence(
            run_id, event, claim_token=token,
            expected_state_fingerprint=fingerprint,
        )
        fingerprint = stored.get("state_fingerprint") or fingerprint
        return stored

    def finish(status, items, comparison, error="", complete=True, *, review=None, restored=None):
        return finish_playlist_update(
            run_id, status=status, actual_video_ids=[item["videoId"] for item in items],
            actual_items=items, observation_complete=complete, differences=comparison["differences"],
            error=error, claim_token=token,
            expected_state_fingerprint=fingerprint,
            identity_review_required=review, restore_verified=restored,
        )

    comparison = requested_comparison
    try:
        fresh = _audit_playlist_items(get_existing_playlist_items(
            ytmusic, playlist_id, expected_items=current, hidden_items=hidden, include_unavailable=rebuilding))
        if action == "supersede_unstarted" or (unstarted and fresh != current):
            reason = "Playlist changed before the first removal"
            finish("verification_failed", fresh, {"differences": []}, reason)
            report.update(action="supersede_unstarted", reason=reason, applied=True,
                          status="verification_failed", actual_items=fresh)
            return report
        if fresh != current and not (continuing_clear and progress.advanced(fresh)):
            raise RuntimeError("Playlist changed after recovery planning; refusing reconciliation")
        if new_exclusions:
            _record_observation(evidence, "reconcile", fresh, verification_matches=False,
                                observation_complete=True, **partial_policy)
        if newly_observed_rejection:
            _record_observation(evidence, "reconcile", fresh, verification_matches=False, identity_review_required=True,
                                differences=requested_comparison["differences"])
        expected = None
        if action == "resume_requested":
            if rebuilding and not refilling:
                _clear_for_refill(ytmusic, playlist_id, fresh, evidence, "reconcile", progress)
                fresh = []
            if rejected_items:
                fresh = _replace_playlist_contents(
                    ytmusic, playlist_id, fresh, [], evidence=evidence, phase="reconcile", hidden_items=hidden,
                    remove_items=rejected_items, require_exact_items=True)
            expected, partial_policy = _sync_playlist_contents(
                ytmusic, playlist_id, fresh, original_requested, evidence=evidence, phase="reconcile",
                allow_partial=True, policy=partial_policy, hidden_items=hidden)
            requested = partial_policy.get("effective_video_ids", original_requested)
            report.update(effective_count=len(requested),
                          publication_mode="partial" if partial_policy else "full")
        elif action == "restore_owned_items":
            expected, _ = _sync_playlist_contents(
                ytmusic, playlist_id, fresh, existing, evidence=evidence,
                phase="restore", preferred_items=_audit_playlist_items(run["existing_items"]), hidden_items=hidden,
            )
        elif action == "append_missing_last":
            expected = _send_playlist_edit(ytmusic, playlist_id, fresh, "add", [requested[-1]],
                phase="reconcile_tail", order=1, evidence=evidence, prefix_comparison=prefix_comparison)
        if expected is not None:
            fresh = get_existing_playlist_items(ytmusic, playlist_id, expected_items=expected,
                                                hidden_items=hidden, include_unavailable=rebuilding)
            if not _same_owned_slots(fresh, expected):
                raise RuntimeError("Recovered playlist differs from acknowledged slots or order")
            report["item_mutations"] = 1
        publishing = action in {"finalize_requested", "append_missing_last", "resume_requested"}
        target = requested if publishing else existing
        comparison = _compare_playlist_video_ids(ytmusic, target, [item["videoId"] for item in fresh])
        if not comparison["matches"]:
            if _identity_review_required(comparison["differences"]):
                phase = "reconcile_tail" if action == "append_missing_last" else "reconcile"
                _record_observation(evidence, phase, fresh, observation_complete=True, verification_matches=False,
                                    identity_review_required=True, differences=comparison["differences"])
            raise RuntimeError("Playlist no longer verifies against the approved recovery target")
        phase = "reconcile_tail" if action == "append_missing_last" or tail_attempted else "reconcile"
        _record_observation(evidence, phase, fresh, reconciliation_action=action, review_checks=review_checks,
                            observation_complete=True, verification_matches=True, **(partial_policy if publishing else {}))
        needs_review = review_required and action == "restore_owned_items"
        if needs_review:
            _record_observation(evidence, "restore", fresh, restore_verified=True, identity_review_required=True)
        status = "recovery_required" if needs_review else (
            "published" if publishing else "restored"
        )
        finish(status, fresh, requested_comparison if needs_review else comparison,
               review=needs_review, restored=action in {"finalize_restored", "restore_owned_items"})
        report.update(applied=True, actual_items=fresh, status=status, identity_review_required=needs_review)
        return report
    except Exception as exc:
        try:
            actual = get_existing_playlist_items(ytmusic, playlist_id, hidden_items=hidden)
            complete = True
        except Exception:
            actual, complete = [], False
        finish("recovery_required", actual, comparison, str(exc), complete,
               review=True if _identity_review_required(comparison["differences"]) else None)
        raise


def main() -> int:
    from operations.validation import sync_run_lock
    from sync_all import load_env_file

    root = Path(__file__).resolve().parents[1]
    load_env_file(root / ".env")
    load_env_file(root / ".secrets" / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--playlist-id", required=True)
    parser.add_argument("--yt-auth", default=str(root / ".secrets" / "browser.json"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--workers-quiescent", action="store_true")
    parser.add_argument("--reclaim-recovery", action="store_true",
                        help="Explicitly take over an interrupted recovery after stopping its worker")
    parser.add_argument("--append-missing-last", action="store_true",
                        help="Explicitly append one missing legacy request tail; never remove existing items")
    args = parser.parse_args()
    if args.apply and not args.workers_quiescent:
        parser.error("--apply requires --workers-quiescent after stopping all workers")
    with bilingual_cache_read_only(), sync_run_lock() if args.apply else nullcontext():
        result = reconcile_playlist_update(
            make_ytmusic(args.yt_auth), args.run_id, args.playlist_id,
            apply=args.apply, workers_quiescent=args.workers_quiescent,
            reclaim_recovery=args.reclaim_recovery,
            append_missing_last=args.append_missing_last,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
