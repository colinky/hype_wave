"""Offline publication and durable recovery checks for incremental playlist edits."""
from copy import deepcopy
from itertools import combinations, permutations
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import hype_db
import ytmusic_playlist_sync as sync
from reconcile_playlist_update import reconcile_playlist_update


class Playlist:
    def __init__(self, videos):
        self.items = [{"videoId": video, "setVideoId": f"original-{i}"} for i, video in enumerate(videos)]
        self.original = deepcopy(self.items)
        self.aliases, self.canonical = {}, {}
        self.artist_ids = {}
        self.adds, self.removes, self.moves, self.timeline = [], [], [], []
        self.move_batches = []
        self.partial_batch = False
        self.intermediate_read = False
        self.pending_reads = []
        self.lag, self.zero_count, self.lose_move, self.lose_add, self.foreign_after_add = 0, False, False, False, False
        self.lose_remove = False
        self.next_slot = 0
        self.language = "en"

    def get_playlist(self, *args, **kwargs):
        items = self.pending_reads.pop(0) if self.pending_reads else self.items
        return {"tracks": deepcopy(items), "trackCount": 0 if self.zero_count and self.adds else len(items)}

    def delay(self, before):
        self.pending_reads = [deepcopy(before) for _ in range(self.lag)]

    def get_song(self, video_id):
        return {"videoDetails": {"videoId": video_id, "title": self.canonical.get(video_id, video_id),
                "author": "Fixture Artist", "lengthSeconds": "200", "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"}}

    def get_watch_playlist(self, videoId):
        return {"tracks": [{"videoId": videoId, "title": self.canonical.get(videoId, videoId),
                "artists": [{"name": "Fixture Artist", "id": self.artist_ids.get(videoId, "UC-fixture")}]}]}

    def get_artist(self, *args):
        return {"name": "Fixture Artist"}

    def add_playlist_items(self, playlist_id, values, duplicates=False):
        before, receipts = deepcopy(self.items), []
        self.adds.append(list(values))
        self.timeline.append("add")
        for value in values:
            self.next_slot += 1
            slot = f"added-{self.next_slot}"
            self.items.append({"videoId": self.aliases.get(value, value), "setVideoId": slot})
            receipts.append({"videoId": value, "setVideoId": slot})
        if self.foreign_after_add:
            self.items[0]["setVideoId"] = "FOREIGN"
        self.delay(before)
        if self.lose_add:
            raise TimeoutError("add applied but response lost")
        return {"status": "STATUS_SUCCEEDED", "playlistEditResults": receipts}

    def remove_playlist_items(self, playlist_id, items):
        before = deepcopy(self.items)
        self.removes.append(deepcopy(items))
        self.timeline.append("remove")
        slots = {item["setVideoId"] for item in items}
        self.items = [item for item in self.items if item["setVideoId"] not in slots]
        self.delay(before)
        if self.lose_remove:
            raise TimeoutError("remove applied but response lost")
        return {"status": "STATUS_SUCCEEDED"}

    def edit_playlist(self, playlist_id, **kwargs):
        if "moveItem" in kwargs:
            before = deepcopy(self.items)
            move = kwargs["moveItem"]
            slot, successor = move if isinstance(move, tuple) else (move, "")
            item = next(item for item in self.items if item["setVideoId"] == slot)
            self.items.remove(item)
            position = next((i for i, item in enumerate(self.items) if item["setVideoId"] == successor), len(self.items))
            self.items.insert(position, item)
            self.moves.append((slot, successor))
            self.timeline.append("move")
            self.delay(before)
            if self.lose_move:
                raise TimeoutError("move applied but response lost")
        return {"status": "STATUS_SUCCEEDED"}

    def _check_auth(self):
        pass

    def _send_request(self, endpoint, body):
        assert endpoint == "browse/edit_playlist" and body["playlistId"] == "fixture"
        before = deepcopy(self.items)
        self.move_batches.append(deepcopy(body["actions"]))
        for index, action in enumerate(body["actions"]):
            assert action["action"] == "ACTION_MOVE_VIDEO_BEFORE"
            self.edit_playlist("fixture", moveItem=(action["setVideoId"], action.get("movedSetVideoIdSuccessor", "")))
            if self.partial_batch:
                break  # An overall success cannot authorize a partially applied batch.
            if index == 0 and self.intermediate_read:
                before = deepcopy(self.items)
        self.delay(before)
        return {"status": "STATUS_SUCCEEDED"}


class PlaylistDeltaTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(directory) / "audit.db"
        self.enterContext(patch.dict(os.environ, {"HYPE_DB_BACKEND": "sqlite"}))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch("psycopg2.connect", side_effect=AssertionError("production DB forbidden")))
        self.enterContext(patch.object(sync.time, "sleep"))
        self.enterContext(sync.bilingual_cache_read_only())

    def publish(self, client, target):
        with patch.object(sync, "make_ytmusic", return_value=client):
            return sync.update_ytmusic_playlist(client, "fixture", target, dry_run=False,
                db_path=self.db, service="apple", job_name="Delta-Fixture")

    def pending_from_previous_day(self, client):
        client.lose_add = True
        with self.assertRaises(sync.PlaylistMutationUncertain):
            self.publish(client, ['a','b'])
        run = self.latest()
        with hype_db.connect(self.db) as conn:
            conn.execute('UPDATE playlist_update_runs SET started_at=? WHERE update_run_id=?',
                         ((datetime.now(timezone.utc)-timedelta(days=2)).isoformat(), run['update_run_id']))
        client.lose_add = False
        return hype_db.get_playlist_update_run(self.db, run['update_run_id'], read_only=True)

    def test_next_day_preserves_ambiguous_history_and_publishes_new_target_without_replaying_add(self):
        client = Playlist(['a'])
        old = self.pending_from_previous_day(client)
        result = self.publish(client, ['a','b','c'])
        self.assertEqual(result['actual_count'], 3)
        self.assertEqual(client.adds, [['b'],['c']])
        closed = hype_db.get_playlist_update_run(self.db, old['update_run_id'], read_only=True)
        self.assertEqual(closed['status'], 'verification_failed')
        self.assertEqual(closed['recovery_payload']['events'][:2], old['recovery_payload']['events'])
        self.assertEqual(closed['requested_items'], old['requested_items'])
        self.assertEqual(closed['actual_video_ids'], ['a','b'])
        self.assertIsNone(hype_db.get_pending_playlist_recovery(self.db, 'fixture'))

    def test_next_day_unstable_observation_keeps_old_audit_and_performs_no_mutation(self):
        client = Playlist(['a'])
        old = self.pending_from_previous_day(client)
        with patch.object(client, 'get_playlist', side_effect=[
            {'tracks':client.items, 'trackCount':2},
            {'tracks':list(reversed(client.items)), 'trackCount':2},
        ]), self.assertRaisesRegex(sync.PlaylistPublicationBlocked, 'still changing'):
            self.publish(client, ['a','b','c'])
        self.assertEqual(client.adds, [['b']])
        self.assertEqual(hype_db.get_playlist_update_run(self.db, old['update_run_id'])['state_fingerprint'], old['state_fingerprint'])

    def test_next_day_can_preserve_and_close_interrupted_legacy_tail_recovery(self):
        client = Playlist(['a'])
        old = self.pending_from_previous_day(client)
        payload = old['recovery_payload']
        payload['claim']['role'] = 'reconcile'
        payload['claim']['capability'] = 'append_missing_last'
        with hype_db.connect(self.db) as conn:
            conn.execute('UPDATE playlist_update_runs SET evidence_version=0,recovery_payload_json=? WHERE update_run_id=?',
                         (json.dumps(payload), old['update_run_id']))
        self.publish(client, ['a','b','c'])
        self.assertEqual(client.adds, [['b'],['c']])
        self.assertEqual(hype_db.get_playlist_update_run(self.db, old['update_run_id'])['status'], 'verification_failed')

    def test_recent_pending_still_blocks_without_replaying_mutations(self):
        client = Playlist(['a'])
        client.lose_add = True
        with self.assertRaises(sync.PlaylistMutationUncertain):
            self.publish(client, ['a','b'])
        with self.assertRaisesRegex(sync.PlaylistPublicationBlocked, 'Recent publication'):
            self.publish(client, ['a','b','c'])
        self.assertEqual(client.adds, [['b']])

    def test_next_day_read_outage_remains_a_publication_block_without_closing_history(self):
        client = Playlist(['a'])
        old = self.pending_from_previous_day(client)
        with patch.object(client, 'get_playlist', side_effect=json.JSONDecodeError('empty','',0)):
            with self.assertRaisesRegex(sync.PlaylistPublicationBlocked, 'stable baseline'):
                self.publish(client, ['a','b','c'])
        self.assertEqual(client.adds, [['b']])
        self.assertEqual(hype_db.get_playlist_update_run(self.db, old['update_run_id'])['state_fingerprint'], old['state_fingerprint'])

    def test_final_read_outage_defers_verification_without_rollback_writes(self):
        client = Playlist(['a','b'])
        original = sync._sync_playlist_contents
        def applied(*args, **kwargs):
            result = original(*args, **kwargs)
            client.get_playlist = lambda *a, **k: (_ for _ in ()).throw(json.JSONDecodeError('empty','',0))
            return result
        with patch.object(sync, '_sync_playlist_contents', side_effect=applied):
            with self.assertRaises(sync.PlaylistObservationUnavailable):
                self.publish(client, ['a','c'])
        self.assertEqual(client.adds, [['c']])
        self.assertEqual(len(client.removes), 1)
        self.assertEqual(self.latest()['status'], 'recovery_required')

    def test_initial_read_outage_does_not_create_a_pending_mutation(self):
        client = Playlist(['a'])
        with patch.object(client, 'get_playlist', side_effect=TimeoutError('read outage')):
            with self.assertRaisesRegex(sync.PlaylistPublicationBlocked, 'source data remains ready'):
                self.publish(client, ['a','b'])
        self.assertEqual(client.adds, [])
        self.assertIsNone(hype_db.get_pending_playlist_recovery(self.db, 'fixture'))
        with hype_db.connect(self.db, read_only=True) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM playlist_update_runs').fetchone()[0], 0)

    def latest(self):
        with hype_db.connect(self.db, read_only=True) as conn:
            run_id = conn.execute("SELECT update_run_id FROM playlist_update_runs ORDER BY created_at DESC,rowid DESC LIMIT 1").fetchone()[0]
        return hype_db.get_playlist_update_run(self.db, run_id, read_only=True)

    def test_one_changed_song_retains_199_original_slots_and_uses_one_move(self):
        videos = [f"song-{i}" for i in range(200)]
        client = Playlist(videos)
        self.publish(client, ["new", *videos[1:]])
        self.assertEqual(client.items[1:], client.original[1:])
        self.assertEqual(client.adds, [["new"]])
        self.assertEqual(client.removes, [[client.original[0]]])
        self.assertEqual(len(client.moves), 1)
        self.assertEqual(len(client.move_batches), 1)
        self.assertEqual(client.timeline, ["add", "remove", "move"])
        self.assertEqual(self.latest()["status"], "published")

    def test_rotation_uses_one_move_without_add_or_remove(self):
        videos = [f"song-{i}" for i in range(100)]
        client = Playlist(videos)
        self.publish(client, [*videos[1:], videos[0]])
        self.assertEqual(client.items, [*client.original[1:], client.original[0]])
        self.assertEqual(len(client.moves), 1)
        self.assertEqual((client.adds, client.removes), ([], []))
        self.assertEqual(sync._recoverable_playlist_items(self.latest()), client.items)

    def test_current_order_performs_no_item_mutation(self):
        client = Playlist(["a", "b", "c"])
        self.publish(client, ["a", "b", "c"])
        self.assertEqual(client.timeline, [])
        self.assertEqual(self.latest()["status"], "skipped_current")

    def test_reverse_100_items_uses_two_requests_and_retains_every_original(self):
        videos = [f"song-{i}" for i in range(100)]
        client = Playlist(videos)
        self.publish(client, list(reversed(videos)))
        self.assertEqual(client.items, list(reversed(client.original)))
        self.assertEqual(len(client.moves), 99)
        self.assertEqual([len(batch) for batch in client.move_batches], [50, 49])
        self.assertEqual((client.adds, client.removes), ([], []))
        self.assertEqual(sync._recoverable_playlist_items(self.latest()), client.items)

    def test_known_intermediate_batch_read_settles_without_replay(self):
        client = Playlist(["a", "b", "c", "d"])
        client.lag, client.intermediate_read = 2, True
        self.publish(client, ["d", "c", "b", "a"])
        self.assertEqual(client.items, list(reversed(client.original)))
        self.assertEqual(len(client.move_batches), 1)

    def test_partial_batch_success_cannot_acknowledge_or_replay(self):
        client = Playlist(["a", "b", "c", "d"])
        client.partial_batch = True
        with self.assertRaises(sync.PlaylistMutationUncertain):
            self.publish(client, ["d", "c", "b", "a"])
        self.assertEqual(len(client.move_batches), 1)
        self.assertEqual(len(client.moves), 1)
        with self.assertRaises(RuntimeError):
            sync._recoverable_playlist_items(self.latest())
        with self.assertRaises(sync.PlaylistPublicationBlocked):
            self.publish(client, ["d", "c", "b", "a"])
        self.assertEqual(len(client.move_batches), 1)

    def test_move_read_json_failure_or_duplicate_page_settles_without_replaying_the_batch(self):
        for error in ("json", "duplicate"):
            with self.subTest(error=error):
                class TransientRead(Playlist):
                    failures = 2

                    def get_playlist(self, *args, **kwargs):
                        if self.move_batches and self.failures:
                            self.failures -= 1
                            if error == "json":
                                raise json.JSONDecodeError("Expecting value", "", 0)
                            items = deepcopy(self.items)
                            items[1] = deepcopy(items[0])
                            return {"tracks": items, "trackCount": len(items)}
                        return super().get_playlist(*args, **kwargs)

                client = TransientRead(["a", "b", "c", "d"])
                self.publish(client, ["d", "c", "b", "a"])
                self.assertEqual(client.items, list(reversed(client.original)))
                self.assertEqual(len(client.move_batches), 1)
                self.assertEqual((client.adds, client.removes), ([], []))
                self.assertEqual(self.latest()["status"], "published")
                self.assertFalse(hype_db.get_pending_playlist_recovery(self.db, "fixture"))

    def test_add_json_decode_error_is_never_replayed_or_assumed_acknowledged(self):
        class LostResponse(Playlist):
            def add_playlist_items(self, *args, **kwargs):
                super().add_playlist_items(*args, **kwargs)
                raise json.JSONDecodeError("Expecting value", "", 0)

        client = LostResponse(["old"])
        with self.assertRaises(sync.PlaylistMutationUncertain):
            self.publish(client, ["new"])
        self.assertEqual([item["videoId"] for item in client.items], ["old", "new"])
        self.assertEqual(client.adds, [["new"]])
        self.assertEqual(client.removes, [])
        self.assertEqual(self.latest()["status"], "recovery_required")
        self.assertEqual(reconcile_playlist_update(client, self.db, self.latest()["update_run_id"], "fixture")["action"], "blocked")

    def test_equivalent_alias_is_retained_and_moved_with_strict_artist_proof(self):
        client = Playlist(["alias", "b", "obsolete"])
        client.canonical["alias"] = "a"
        self.publish(client, ["b", "a"])
        self.assertEqual(client.items, [client.original[1], client.original[0]])
        self.assertEqual(client.adds, [])
        self.assertEqual(client.removes, [[client.original[2]]])
        self.assertEqual(len(client.moves), 1)

    def test_same_title_from_different_artist_is_replaced_instead_of_reused(self):
        client = Playlist(["alias", "b"])
        client.canonical["alias"] = "a"
        client.artist_ids["alias"] = "UC-other"
        self.publish(client, ["a", "b"])
        self.assertEqual(client.adds, [["a"]])
        self.assertEqual(client.removes, [[client.original[0]]])
        self.assertEqual(client.items[1], client.original[1])

    def test_known_old_reads_after_add_remove_and_move_settle_without_replaying(self):
        client = Playlist(["a", "b", "obsolete"])
        client.lag = 2
        self.publish(client, ["new", "b", "a"])
        self.assertEqual([item["videoId"] for item in client.items], ["new", "b", "a"])
        self.assertEqual(client.adds, [["new"]])
        self.assertEqual(len(client.removes), 1)
        self.assertEqual(len(client.moves), 2)

    def test_stale_zero_count_preserves_items_and_delta_publication(self):
        client = Playlist(["a", "obsolete"])
        client.zero_count = True
        self.publish(client, ["new", "a"])
        self.assertEqual(client.items[-1], client.original[0])
        self.assertEqual(client.adds, [["new"]])
        self.assertEqual(client.removes, [[client.original[1]]])
        self.assertEqual(self.latest()["status"], "published")

    def test_rejected_only_new_song_restores_originals_without_readding_them(self):
        client = Playlist(["old"])
        client.aliases["new"] = "unrelated"
        with self.assertRaisesRegex(RuntimeError, "identity"):
            self.publish(client, ["new"])
        self.assertEqual(client.items, client.original)
        self.assertEqual(client.adds, [["new"]])
        self.assertEqual(len(client.removes), 1)
        self.assertTrue(all(item["setVideoId"].startswith("added-") for item in client.removes[0]))
        self.assertEqual(self.latest()["status"], "recovery_required")
        self.assertTrue(self.latest()["identity_review_required"])

    def test_partial_policy_omits_bad_addition_and_keeps_unchanged_original(self):
        client = Playlist(["keep", "obsolete"])
        client.aliases["bad"] = "unrelated"
        summary = self.publish(client, ["keep", "good", "bad"])
        self.assertEqual((summary['publication_mode'], summary['requested_count'], summary['actual_count']), ('partial',3,2))
        self.assertEqual(client.items[0], client.original[0])
        self.assertEqual([item["videoId"] for item in client.items], ["keep", "good"])
        run = self.latest()
        self.assertEqual((run["status"], run["publication_mode"]), ("published", "partial"))
        self.assertEqual(run["effective_video_ids"], ["keep", "good"])
        self.assertEqual(run["excluded_items"][0]["position"], 3)
        self.assertFalse(hype_db.get_pending_playlist_recovery(self.db, "fixture"))

    def test_fresh_indie_excludes_only_the_acknowledged_replacement(self):
        target = [f"track-{i}" for i in range(147)]
        old, replacement = "RbIRMmRxjPk", "12nFqoAGS7Q"
        target[81] = old
        client = Playlist(target[:75])
        client.aliases[old] = replacement
        client.canonical[old] = client.canonical[replacement] = "Love me private"
        watch = client.get_watch_playlist
        with patch.object(client, "get_watch_playlist", side_effect=lambda videoId:
                          watch("recommendation" if videoId == old else videoId)):
            result = self.publish(client, target)
        self.assertEqual((result["publication_mode"], result["actual_count"]), ("partial", 146))
        self.assertEqual(result["excluded_items"], [{"position": 82, "requested_video_id": old,
            "actual_video_id": replacement, "reason": "requested_artist_identity_unavailable"}])
        self.assertEqual([r["videoId"] for r in client.items], target[:81] + target[82:])

    def test_daily_updates_visible_chart_and_remembers_deleted_slot(self):
        target = [f"track-{i}" for i in range(100)]
        target[80] = "tbE8wcvQMyk"
        client = Playlist(target)
        self.publish(client, target)
        deleted = client.items.pop(80)
        get_song = client.get_song
        get_playlist = client.get_playlist
        target = [target[1], "new", *target[2:]]
        with patch.object(client, "get_playlist", side_effect=lambda *a, **kw:
                          dict(get_playlist(*a, **kw), trackCount=len(client.items) + 1)), \
                patch.object(client, "get_song", side_effect=lambda vid:
                    {"playabilityStatus": {"status": "ERROR", "reason": "This video has been removed by the uploader"}}
                    if vid == deleted["videoId"] else get_song(vid)):
            summary = self.publish(client, target)
            self.assertEqual((summary["publication_mode"], summary["actual_count"]), ("partial", 99))
            self.assertIsNone(summary["excluded_items"][0]["actual_video_id"])
            run = self.latest()
            snapshot = run["recovery_payload"]["snapshot"]
            self.assertEqual((snapshot["visible_count"], snapshot["reported_count"]), (99, 100))
            self.assertEqual(snapshot["hidden_items"][0]["set_video_id"], deleted["setVideoId"])
            self.assertEqual([r["videoId"] for r in client.items], target[:80] + target[81:])
            self.assertNotIn(deleted, [r for chunk in client.removes for r in chunk])
            ops = len(client.timeline)
            unchanged = self.publish(client, target)
            self.assertEqual((unchanged["status"], unchanged["publication_mode"]), ("skipped_current", "partial"))
            self.assertTrue(self.latest()["partial_verified"])
            self.assertEqual(len(client.timeline), ops)
            self.assertEqual(self.publish(client, target[:80] + target[81:])["publication_mode"], "full")

    def test_hidden_baseline_rejects_unexplained_gaps_and_foreign_edits(self):
        for case in ("no history", "no removal proof", "reordered", "foreign slot", "larger gap", "duplicate slot"):
            with self.subTest(case=case):
                self.db = self.db.with_name(case + ".db")
                client = Playlist(["a", "deleted", "b"])
                if case != "no history":
                    self.publish(client, ["a", "deleted", "b"])
                client.items.pop(1)
                if case == "reordered":
                    client.items.reverse()
                if case == "foreign slot":
                    client.items[0]["setVideoId"] = "external"
                if case == "duplicate slot":
                    client.items[0]["setVideoId"] = client.items[1]["setVideoId"]
                with patch.object(client, "get_playlist", return_value={
                        "tracks": client.items, "trackCount": 4 if case == "larger gap" else 3}), \
                        patch.object(sync, "_deleted_video_reason", return_value="") as lookup, \
                        patch.object(sync, "_read_public_playlist", return_value=[]), \
                        self.assertRaises(sync.PlaylistPublicationBlocked):
                    self.publish(client, ["b", "new", "a"])
                self.assertEqual(lookup.call_count, int(case == "no removal proof"))
                self.assertFalse(client.timeline)

    def test_weekly_public_deletion_allows_full_then_partial_in_original_order(self):
        client = Playlist(["a", "old", "b"])
        self.publish(client, ["a", "old", "b"])
        client.items = [{"videoId": "b", "setVideoId": "edited-b"},
                        {"videoId": "a", "setVideoId": "edited-a"}]
        read = client.get_playlist
        entries = [{"id": "b"}, {"id": "deleted", "title": "[Deleted video]"}, {"id": "a"}]
        with patch.object(client, "get_playlist", side_effect=lambda *a, **kw:
                          dict(read(*a, **kw), trackCount=len(client.items) + 1)), \
                patch.object(sync, "_read_public_playlist", return_value=entries) as public:
            full = self.publish(client, ["a", "new", "b"])
            self.assertEqual((full["publication_mode"], full["actual_count"]), ("full", 3))
            partial = self.publish(client, ["new", "deleted", "b", "a"])
            self.assertEqual((partial["publication_mode"], partial["actual_count"]), ("partial", 3))
            self.assertEqual([row["videoId"] for row in client.items], ["new", "b", "a"])
            self.assertEqual(partial["excluded_items"], [{"position": 2, "requested_video_id": "deleted",
                             "actual_video_id": None, "reason": "confirmed_deleted_hidden"}])
            self.assertEqual(public.call_count, 2)
            self.assertTrue(self.latest()["partial_verified"])

    def hide_deleted(self, client):
        def music_read(*args, **kwargs):
            return {"tracks": deepcopy([r for r in client.items if r["videoId"] != "deleted"]),
                    "trackCount": len(client.items)}

        def owner_read(*args):
            return [{"id": r["videoId"], "setVideoId": r["setVideoId"],
                     "title": "Song deleted" if r["videoId"] == "deleted" else r["videoId"]} for r in client.items]

        self.enterContext(patch.object(client, "get_playlist", side_effect=music_read))
        self.enterContext(patch.object(sync, "_read_owned_playlist_slots", side_effect=owner_read))
        return music_read

    def test_repeated_101_vs_100_clears_all_slots_then_refills_same_playlist(self):
        target = [f"song-{i}" for i in range(100)]
        client = Playlist([*target, "deleted"])
        self.hide_deleted(client)
        original_slots = [r["setVideoId"] for r in client.items]
        result = self.publish(client, target)
        self.assertEqual((result["status"], result["publication_mode"], result["actual_count"]),
                         ("published", "full", 100))
        self.assertEqual([r["setVideoId"] for batch in client.removes for r in batch], original_slots)
        self.assertEqual(client.timeline, ["remove"] * 3 + ["add"] * 2)
        self.assertEqual([r["videoId"] for r in client.items], target)
        self.assertEqual(self.publish(client, target)["status"], "skipped_current")
        self.assertEqual(len(client.timeline), 5)

    def test_refill_omits_only_confirmed_deleted_target_at_its_original_rank(self):
        client = Playlist(["old", "deleted", "a"])
        self.hide_deleted(client)
        result = self.publish(client, ["b", "deleted", "a"])
        self.assertEqual((result["publication_mode"], result["actual_count"]), ("partial", 2))
        self.assertEqual(result["excluded_items"][0]["position"], 2)
        self.assertEqual([row["videoId"] for row in client.items], ["b", "a"])
        self.assertEqual(client.timeline, ["remove", "add"])

    def test_failed_empty_verification_never_adds_and_can_resume(self):
        client = Playlist(["a", "deleted"])
        music_read = self.hide_deleted(client)
        with patch.object(client, "get_playlist", side_effect=lambda *a, **kw:
                          music_read() if client.items else {"tracks": [], "trackCount": 1}):
            with self.assertRaises(sync.StablePlaylistCountMismatch):
                self.publish(client, ["b"])
        self.assertEqual(client.timeline, ["remove"])
        run = self.latest()
        self.assertEqual(run["status"], "recovery_required")
        report = reconcile_playlist_update(client, self.db, run["update_run_id"], "fixture",
                                          apply=True, workers_quiescent=True)
        self.assertEqual(report["status"], "published")
        self.assertEqual(client.timeline, ["remove", "add"])

    def test_interrupted_clear_resumes_from_acknowledged_remaining_slots(self):
        client = Playlist([f"song-{i}" for i in range(51)] + ["deleted"])
        self.hide_deleted(client)
        real = sync._observe_playlist_transition
        def interrupt(*args, **kwargs):
            if len(client.removes) == 1:
                raise KeyboardInterrupt()
            return real(*args, **kwargs)
        with patch.object(sync, "_observe_playlist_transition", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.publish(client, ["b", "c"])
        report = reconcile_playlist_update(client, self.db, self.latest()["update_run_id"], "fixture",
                                          apply=True, workers_quiescent=True)
        self.assertEqual((report["status"], client.timeline), ("published", ["remove", "remove", "add"]))
        self.assertEqual([r["videoId"] for r in client.items], ["b", "c"])

    def test_reset_lost_removal_receipt_blocks_replay(self):
        client = Playlist(["a", "deleted"])
        self.hide_deleted(client)
        client.lose_remove = True
        with self.assertRaises(sync.PlaylistMutationUncertain):
            self.publish(client, ["b"])
        report = reconcile_playlist_update(client, self.db, self.latest()["update_run_id"], "fixture")
        self.assertEqual((report["action"], client.timeline), ("blocked", ["remove"]))

    def test_owned_reader_recovers_deleted_row_from_paginated_removal_menu(self):
        client = Playlist([])
        shelf = {"playlistId": "fixture", "contents": [
            {"musicResponsiveListItemRenderer": {"playlistItemData": {"videoId": "a", "playlistSetVideoId": "s1"}}},
            {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": "next"}}}}]}
        page = {"contents": {"twoColumnBrowseResultsRenderer": {"secondaryContents": {"sectionListRenderer": {
            "contents": [{"musicPlaylistShelfRenderer": shelf}]}}}}}
        deleted = {"musicResponsiveListItemRenderer": {
            "flexColumns": [{"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": "Song deleted"}]}}}],
            "menu": {"menuRenderer": {"items": [{"menuServiceItemRenderer": {"serviceEndpoint": {
                "playlistEditEndpoint": {"playlistId": "fixture", "actions": [
                    {"action": "ACTION_REMOVE_VIDEO", "removedVideoId": "d", "setVideoId": "s2"}]}}}}]}}}}
        next_page = {"onResponseReceivedActions": [{"appendContinuationItemsAction": {"continuationItems": [deleted]}}]}
        with patch.object(client, "_send_request", side_effect=[page, next_page]):
            full, exclusions = sync._complete_playlist_slots(client, "fixture", sync.StablePlaylistCountMismatch(
                "missing", [{"videoId": "a", "setVideoId": "s1"}], 2))
        self.assertEqual(([r["setVideoId"] for r in full], exclusions), (["s1", "s2"], ["d"]))
        shelf["contents"] = []
        with patch.object(client, "get_playlist", side_effect=IndexError("empty shelf")), \
                patch.object(client, "_send_request", return_value=page):
            self.assertEqual(sync.get_existing_playlist_items(client, "fixture", verify_empty=True), [])

    def test_transient_count_difference_keeps_the_existing_slots(self):
        client = Playlist(["a"])
        ok = client.get_playlist()
        with patch.object(client, "get_playlist", side_effect=[dict(ok, trackCount=2), ok]), \
                patch.object(sync, "_read_owned_playlist_slots") as owner:
            self.assertEqual(self.publish(client, ["a"])["status"], "skipped_current")
        owner.assert_not_called()
        self.assertEqual(client.timeline, [])

    def test_public_deletion_rejects_unexplained_or_unstable_items(self):
        client = Playlist(["a", "b"])
        missing = sync.StablePlaylistCountMismatch("missing", client.items, 3)
        deleted = {"id": "d", "title": "[Deleted video]"}
        with patch.object(client, "get_playlist", return_value={"tracks": client.items, "trackCount": 3}):
            for entries in [[{"id": "a"}, {"id": "b"}],
                            [{"id": "a"}, {"id": "b"}, {**deleted, "title": "[Private video]"}],
                            [{"id": "a"}, {"id": "b"}, {**deleted, "channel_id": "artist"}],
                            [{"id": "a"}, {"id": "b"}, {**deleted, "id": "a"}],
                            [{"id": "b"}, deleted, {"id": "a"}]]:
                with self.subTest(entries=entries), patch.object(sync, "_read_public_playlist", return_value=entries), \
                        self.assertRaises(ValueError):
                    sync._public_hidden_items(client, "fixture", missing)
        with patch.object(sync, "_read_public_playlist", return_value=[{"id":"a"}, deleted, {"id":"b"}]), \
                patch.object(client, "get_playlist", return_value={"tracks": client.items[::-1], "trackCount": 3}), \
                self.assertRaisesRegex(RuntimeError, "changed"):
            sync._public_hidden_items(client, "fixture", missing)

    def test_hidden_track_as_only_target_preserves_the_visible_playlist(self):
        client = Playlist(["keep", "deleted"])
        self.publish(client, ["keep", "deleted"])
        client.items.pop()
        with patch.object(client, "get_playlist", return_value={"tracks": client.items, "trackCount": 2}), \
                patch.object(sync, "_deleted_video_reason", return_value="This video was deleted"), \
                self.assertRaises(sync.PlaylistPublicationBlocked):
            self.publish(client, ["deleted"])
        self.assertEqual([item["videoId"] for item in client.items], ["keep"])
        self.assertFalse(client.timeline)

    def test_combined_omissions_survive_interruptions_without_repeating_edits(self):
        for stop in ("add", "observe", "remove"):
            with self.subTest(stop=stop):
                self.db = self.db.with_name(stop + ".db")
                client = Playlist(["a", "deleted", "b"])
                self.publish(client, ["a", "deleted", "b"])
                client.items.pop(1)
                client.aliases["old"] = "replacement"
                client.canonical["replacement"] = "old"
                watch, playlist = client.get_watch_playlist, client.get_playlist
                append = hype_db.append_playlist_update_evidence

                def crash(*args, **kwargs):
                    event = append(*args, **kwargs)
                    if ((stop == "observe" and len(event.get("excluded_items", [])) == 2)
                            or (event["operation"] == stop and event["state"] == "ack")):
                        raise SystemExit("crash after audit commit")
                    return event

                with patch.object(client, "get_playlist", side_effect=lambda *a, **kw:
                                  dict(playlist(*a, **kw), trackCount=len(client.items) + 1)), \
                        patch.object(sync, "_deleted_video_reason", return_value="Song deleted"), \
                        patch.object(client, "get_watch_playlist", side_effect=lambda videoId:
                                     watch("recommendation" if videoId == "old" else videoId)), \
                        patch.object(sync, "make_ytmusic", return_value=client):
                    with patch("hype_db.append_playlist_update_evidence", side_effect=crash), self.assertRaises(SystemExit):
                        self.publish(client, ["deleted", "b", "old", "a", "new"])
                    run = self.latest()
                    self.assertEqual([row["position"] for row in run["excluded_items"]], [1] if stop == "add" else [1, 3])
                    result = reconcile_playlist_update(client, self.db, run["update_run_id"], "fixture",
                                                       apply=True, workers_quiescent=True)
                self.assertEqual(result["status"], "published")
                self.assertTrue(self.latest()["partial_verified"])
                self.assertEqual([row["position"] for row in self.latest()["excluded_items"]], [1, 3])
                self.assertEqual([row["videoId"] for row in client.items], ["b", "a", "new"])
                self.assertEqual(client.adds, [["old", "new"]])
                self.assertEqual([row["videoId"] for group in client.removes for row in group], ["replacement"])

    def test_hidden_recovery_requires_unchanged_slots_and_durable_receipts(self):
        for conflict in ("foreign", "lost response", "next day"):
            with self.subTest(conflict=conflict):
                self.db = self.db.with_name(conflict + ".db")
                client = Playlist(["old", "deleted"])
                self.publish(client, ["old", "deleted"])
                client.items.pop()
                playlist = client.get_playlist
                append = hype_db.append_playlist_update_evidence

                def stop(*args, **kwargs):
                    event = append(*args, **kwargs)
                    if event["operation"] == "add" and event["state"] == "ack":
                        raise SystemExit("stopped after acknowledged add")
                    return event

                with patch.object(client, "get_playlist", side_effect=lambda *a, **kw:
                                  dict(playlist(*a, **kw), trackCount=len(client.items) + 1)), \
                        patch.object(sync, "_deleted_video_reason", return_value="Song deleted"):
                    client.lose_add = conflict == "lost response"
                    with patch("hype_db.append_playlist_update_evidence", side_effect=stop), \
                            self.assertRaises((sync.PlaylistMutationUncertain, SystemExit)):
                        self.publish(client, ["old", "new", "deleted"])
                    run = self.latest()
                    if conflict == "foreign":
                        client.items[-1]["setVideoId"] = "unowned"
                    if conflict == "next day":
                        with hype_db.connect(self.db) as conn:
                            conn.execute("UPDATE playlist_update_runs SET started_at=? WHERE update_run_id=?",
                                         ((datetime.now(timezone.utc) - timedelta(days=2)).isoformat(), run["update_run_id"]))
                        self.assertEqual(self.publish(client, ["new", "old", "deleted"])["actual_count"], 2)
                        self.assertTrue(hype_db.get_playlist_update_run(self.db, run["update_run_id"])["partial_verified"])
                    else:
                        plan = reconcile_playlist_update(client, self.db, run["update_run_id"], "fixture")
                        self.assertEqual(plan["action"], "blocked")
                        self.assertEqual(self.latest()["status"], run["status"])
                    self.assertEqual(client.adds, [["new"]])
                    self.assertFalse(client.removes)

    def test_lost_add_response_leaves_originals_untouched_and_blocks_next_run(self):
        client = Playlist(["a", "old"])
        client.lose_add = True
        with self.assertRaises(sync.PlaylistMutationUncertain):
            self.publish(client, ["a", "new"])
        self.assertEqual(client.items[:2], client.original)
        self.assertEqual(client.removes, [])
        self.assertEqual(client.moves, [])
        with self.assertRaises(sync.PlaylistPublicationBlocked):
            self.publish(client, ["a", "new"])
        self.assertEqual(client.adds, [["new"]])

    def test_lost_move_response_or_ack_commit_never_replays_or_rolls_back(self):
        append = hype_db.append_playlist_update_evidence
        for failure in ("response", "ack_commit"):
            with self.subTest(failure=failure):
                self.db = self.db.with_name(f"{failure}.db")
                client = Playlist(["a", "b", "c"])
                client.lose_move = failure == "response"
                def evidence(*args, **kwargs):
                    if failure == "ack_commit" and args[2]["operation"] == "move_batch" and args[2]["state"] == "ack":
                        raise RuntimeError("ACK commit failed")
                    return append(*args, **kwargs)
                with patch("hype_db.append_playlist_update_evidence", side_effect=evidence), \
                        self.assertRaises(sync.PlaylistMutationUncertain):
                    self.publish(client, ["b", "a", "c"])
                self.assertEqual(len(client.moves), 1)
                self.assertEqual((client.adds, client.removes), ([], []))
                self.assertEqual(self.latest()["status"], "recovery_required")
                with self.assertRaises(RuntimeError):
                    sync._recoverable_playlist_items(self.latest())

    def test_lost_remove_response_keeps_retained_slot_and_blocks_reordering(self):
        client = Playlist(["keep", "obsolete"])
        client.lose_remove = True
        with self.assertRaises(sync.PlaylistMutationUncertain):
            self.publish(client, ["new", "keep"])
        self.assertEqual(client.items[0], client.original[0])
        self.assertEqual(client.adds, [["new"]])
        self.assertEqual(len(client.removes), 1)
        self.assertEqual(client.moves, [])
        self.assertEqual(self.latest()["status"], "recovery_required")

    def test_intent_commit_failure_prevents_move_request(self):
        client = Playlist(["a", "b"])
        append = hype_db.append_playlist_update_evidence
        def fail_intent(*args, **kwargs):
            if args[2]["operation"] == "move_batch" and args[2]["state"] == "intent":
                raise RuntimeError("intent commit failed")
            return append(*args, **kwargs)
        with patch("hype_db.append_playlist_update_evidence", side_effect=fail_intent), self.assertRaises(RuntimeError):
            self.publish(client, ["b", "a"])
        self.assertEqual(client.items, client.original)
        self.assertEqual(client.timeline, [])
        self.assertEqual(self.latest()["status"], "restored")

    def test_crash_after_move_ack_reconciles_by_moving_original_slots_only(self):
        videos = [f"song-{i}" for i in range(60)]
        client = Playlist(videos)
        append = hype_db.append_playlist_update_evidence
        def crash(*args, **kwargs):
            event = append(*args, **kwargs)
            if args[2]["operation"] == "move_batch" and args[2]["state"] == "ack":
                raise SystemExit("crash after durable ACK")
            return event
        with patch("hype_db.append_playlist_update_evidence", side_effect=crash), self.assertRaises(SystemExit):
            self.publish(client, list(reversed(videos)))
        run = self.latest()
        self.assertEqual(sync._recoverable_playlist_items(run), client.items)
        plan = reconcile_playlist_update(client, self.db, run["update_run_id"], "fixture")
        self.assertEqual(plan["action"], "restore_owned_items")
        with self.assertRaisesRegex(RuntimeError, "workers"):
            reconcile_playlist_update(client, self.db, run["update_run_id"], "fixture", apply=True)
        result = reconcile_playlist_update(client, self.db, run["update_run_id"], "fixture",
            apply=True, workers_quiescent=True)
        self.assertEqual(result["status"], "restored")
        self.assertEqual(client.items, client.original)
        self.assertEqual((client.adds, client.removes), ([], []))

    def test_foreign_slot_after_add_stops_before_removal_or_reorder(self):
        client = Playlist(["a", "old"])
        client.foreign_after_add = True
        with self.assertRaisesRegex(RuntimeError, "slots"):
            self.publish(client, ["a", "new"])
        self.assertEqual(client.removes, [])
        self.assertEqual(client.moves, [])
        self.assertEqual(self.latest()["status"], "recovery_required")

    def test_unacknowledged_move_cannot_finalize_matching_old_snapshot(self):
        client = Playlist(["a", "b"])
        run_id = hype_db.record_playlist_update(self.db, playlist_id="fixture", service="apple", job_name="Delta-Fixture",
            requested_video_ids=["b", "a"], existing_items=client.items, claim_token="owner")
        hype_db.append_playlist_update_evidence(self.db, run_id, {"phase": "publish", "operation": "move",
            "state": "intent", "items": [client.items[0]], "before_items": client.items,
            "successor_set_video_id": "", "attempt": 1}, claim_token="owner")
        hype_db.finish_playlist_update(self.db, run_id, status="recovery_required", actual_items=client.items, claim_token="owner")
        plan = reconcile_playlist_update(client, self.db, run_id, "fixture")
        self.assertEqual(plan["action"], "blocked")
        self.assertEqual(client.timeline, [])

    def test_move_receipt_rejects_wrong_successor_incomplete_or_wrong_order(self):
        client = Playlist(["a", "b", "c"])
        run_id = hype_db.record_playlist_update(self.db, playlist_id="fixture", service="apple", job_name="Delta-Fixture",
            requested_video_ids=["b", "a", "c"],
            existing_items=client.items, claim_token="owner")
        intent = hype_db.append_playlist_update_evidence(self.db, run_id, {"phase": "publish", "operation": "move",
            "state": "intent", "items": [client.items[0]], "before_items": client.items,
            "successor_set_video_id": "original-2"}, claim_token="owner")
        correct = [client.items[1], client.items[0], client.items[2]]
        for after, successor in ((correct[:-1], "original-2"), (client.items, "original-2"), (correct, "")):
            with self.assertRaises(ValueError):
                hype_db.append_playlist_update_evidence(self.db, run_id, {"phase": "publish", "operation": "move",
                    "state": "ack", "items": [client.items[0]], "after_items": after,
                    "successor_set_video_id": successor, "intent_seq": intent["seq"]}, claim_token="owner")

    def test_batch_receipt_requires_exact_plan_items_and_complete_order(self):
        client = Playlist(["a", "b", "c"])
        run_id = hype_db.record_playlist_update(self.db, playlist_id="fixture", service="apple", job_name="Delta-Fixture",
            requested_video_ids=["c", "b", "a"], existing_items=client.items, claim_token="owner")
        moves = [{"set_video_id": "original-1", "successor_set_video_id": "original-0"},
                 {"set_video_id": "original-2", "successor_set_video_id": "original-1"}]
        event = {"phase": "publish", "operation": "move_batch", "items": client.items[1:], "moves": moves}
        intent = hype_db.append_playlist_update_evidence(self.db, run_id,
            {**event, "state": "intent", "before_items": client.items}, claim_token="owner")
        correct = list(reversed(client.items))
        wrong_plan = [moves[0], {**moves[1], "successor_set_video_id": ""}]
        for changes in ({"after_items": correct[:-1]}, {"after_items": client.items}, {"moves": wrong_plan},
                        {"items": list(reversed(client.items[1:]))}):
            with self.assertRaises(ValueError):
                hype_db.append_playlist_update_evidence(self.db, run_id,
                    {**event, "state": "ack", "intent_seq": intent["seq"], "after_items": correct, **changes}, claim_token="owner")
        hype_db.append_playlist_update_evidence(self.db, run_id,
            {**event, "state": "ack", "intent_seq": intent["seq"], "after_items": correct}, claim_token="owner")
        self.assertEqual(sync._recoverable_playlist_items(hype_db.get_playlist_update_run(self.db, run_id)), correct)

    def test_minimum_moves_reach_every_six_item_permutation(self):
        baseline = [str(i) for i in range(6)]
        items = [{"videoId": slot, "setVideoId": slot} for slot in baseline]
        for target in permutations(baseline):
            positions = {slot: i for i, slot in enumerate(target)}
            longest = max(len(subset) for size in range(7) for subset in combinations(baseline, size)
                          if [positions[slot] for slot in subset] == sorted(positions[slot] for slot in subset))
            stationary = sync._stationary_playlist_slots(baseline, list(target))
            self.assertEqual(len(stationary), longest)
            after, successor = items, ""
            for slot in reversed(target):
                if slot not in stationary:
                    after = sync._moved_playlist_items(after, slot, successor)
                successor = slot
            self.assertEqual(sync._playlist_slots(after), list(target))


if __name__ == "__main__":
    unittest.main()
