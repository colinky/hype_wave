"""Metadata transport failures cannot authorize removal of existing playlist slots."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from ytmusicapi.parsers.watch import parse_watch_playlist
import hype_db
import ytmusic_playlist_sync as sync
from test_playlist_delta import Playlist


def watch_payload(rows):
    queue = {"playlistPanelRenderer": {"contents": rows}}
    tab = {"tabRenderer": {"content": {"musicQueueRenderer": {"content": queue}}}}
    return {"contents": {"singleColumnMusicWatchNextResultsRenderer": {"tabbedRenderer": {
        "watchNextTabbedResultsRenderer": {"tabs": [tab]}}}}}


def watch_row(video_id):
    return {"playlistPanelVideoRenderer": {
        "videoId": video_id, "title": {"runs": [{"text": "404 (New Era)"}]},
        "menu": {"menuRenderer": {"items": []}},
        "longBylineText": {"runs": [{"text": "KiiiKiii", "navigationEndpoint": {
            "browseEndpoint": {"browseId": "UCfCiP0obFQZOB6fJqN-eF8A"}}}]},
    }}


class MetadataOutageTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "audit.db"
        self.enterContext(patch.dict(os.environ, {"HYPE_DB_BACKEND": "sqlite"}))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch("psycopg2.connect", side_effect=AssertionError("production DB forbidden")))
        self.enterContext(patch.object(sync.time, "sleep"))
        self.enterContext(sync.bilingual_cache_read_only())

    def publish(self, client, target):
        with patch.object(sync, "make_ytmusic", return_value=client):
            return sync.update_ytmusic_playlist(client, "fixture", target, dry_run=False,
                                               db_path=self.db, service="apple", job_name="Outage-Fixture")

    def test_transient_decode_error_retries_read_and_caches_only_success(self):
        client = Playlist(["song"])
        payload = client.get_song("song")
        client.get_song = Mock(side_effect=[json.JSONDecodeError("empty", "", 0), requests.Timeout(), payload])
        memo = {}
        self.assertFalse(sync._playlist_video_details(client, "song", memo)["error"])
        self.assertFalse(sync._playlist_video_details(client, "song", memo)["error"])
        self.assertEqual(client.get_song.call_count, 3)

    def test_one_failed_initial_substitution_preserves_every_original(self):
        client = Playlist(["keep", "alias", "old"])
        client.canonical["alias"] = "song"
        client.get_song = Mock(side_effect=json.JSONDecodeError("empty", "", 0))
        with self.assertRaisesRegex(RuntimeError, "preserving"):
            self.publish(client, ["keep", "song", "new"])
        self.assertEqual(client.items, client.original)
        self.assertEqual(client.timeline, [])

    def test_404_keeps_original_slot_when_recommendation_and_counterpart_lack_video_id(self):
        old, requested = "MUny_GDYIDM", "KL7km3PxilQ"
        client = Playlist([old, "keep"])
        client.canonical = dict.fromkeys((old, requested), "404 (New Era)")
        client.artist_ids[requested] = "UCfCiP0obFQZOB6fJqN-eF8A"
        broken = watch_row("unused")
        del broken["playlistPanelVideoRenderer"]["videoId"]
        wrapper = {"playlistPanelVideoWrapperRenderer": {"primaryRenderer": watch_row(old),
                   "counterpart": [{"counterpartRenderer": broken}]}}
        rows = [broken, wrapper]
        normal_watch = client.get_watch_playlist
        def watch(videoId):
            return {"tracks": parse_watch_playlist(rows)} if videoId == old else normal_watch(videoId)
        client.get_watch_playlist = watch
        normal_send = client._send_request
        reads = []
        def send(endpoint, body):
            if endpoint == "next":
                reads.append(body["videoId"])
                return watch_payload(rows)
            return normal_send(endpoint, body)
        client._send_request = send
        result = self.publish(client, ["keep", requested])
        self.assertEqual(result["status"], "published")
        self.assertEqual(reads, [old, old])  # One recovery read for each locale.
        self.assertEqual(client.items, list(reversed(client.original)))
        self.assertEqual((client.adds, client.removes), ([], []))

    def test_video_id_recovery_requires_one_identifiable_primary_track(self):
        old = "MUny_GDYIDM"
        target = watch_row(old)
        missing_id = watch_row(old)
        del missing_id["playlistPanelVideoRenderer"]["videoId"]
        unavailable = watch_row(old)
        unavailable["playlistPanelVideoRenderer"]["unplayableText"] = {"simpleText": "Unavailable"}
        counterpart_only = {"playlistPanelVideoWrapperRenderer": {"primaryRenderer": watch_row("other"),
                            "counterpart": [{"counterpartRenderer": target}]}}
        for rows in ([missing_id], [counterpart_only], [target, target], [unavailable]):
            with self.subTest(rows=rows):
                client = Mock()
                client.get_watch_playlist.side_effect = KeyError("videoId")
                client._send_request.return_value = watch_payload(rows)
                with self.assertRaisesRegex(RuntimeError, old):
                    sync._watch_playlist_for_metadata(client, old)
                self.assertEqual(client._send_request.call_count, 1)

    def test_normal_watch_has_no_extra_read_and_unknown_key_still_propagates(self):
        client = Mock()
        client.get_watch_playlist.return_value = {"tracks": [{"videoId": "ordinary"}]}
        self.assertEqual(sync._watch_playlist_for_metadata(client, "ordinary"), client.get_watch_playlist.return_value)
        client.get_watch_playlist.side_effect = KeyError("unexpected")
        with self.assertRaises(KeyError):
            sync._watch_playlist_for_metadata(client, "ordinary")
        client._send_request.assert_not_called()

    def test_missing_tab_endpoint_still_reads_the_queue_with_one_request(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                rows = [watch_row("ordinary"), watch_row("other")]
                if partial:
                    del rows[1]["playlistPanelVideoRenderer"]["videoId"]
                client = Mock()
                client.get_watch_playlist.side_effect = KeyError("endpoint")
                client._send_request.return_value = watch_payload(rows)
                result = sync._watch_playlist_for_metadata(client, "ordinary")
                self.assertEqual([t["videoId"] for t in result["tracks"]], ["ordinary"] if partial else ["ordinary", "other"])
                self.assertEqual(client._send_request.call_count, 1)

    def test_failed_alias_lookup_before_add_preserves_original_slots(self):
        client = Playlist(["alias", "keep"])
        client.canonical["alias"] = "song"
        client.get_song = Mock(side_effect=json.JSONDecodeError("empty", "", 0))
        # Known IDs in other positions bypass initial positional metadata reads.
        with self.assertRaisesRegex(RuntimeError, "preserving"):
            self.publish(client, ["keep", "song"])
        self.assertEqual(client.items, client.original)
        self.assertEqual(client.timeline, [])

    def test_failure_after_add_restores_originals_and_removes_only_new_slots(self):
        client = Playlist(["keep", "obsolete"])
        client.aliases["new"] = "alias"
        client.canonical["alias"] = "new"
        original_get = client.get_song
        def get_song(video_id):
            if client.adds and video_id == "alias":
                raise json.JSONDecodeError("empty", "", 0)
            return original_get(video_id)
        client.get_song = get_song
        with self.assertRaisesRegex(RuntimeError, "restored"):
            self.publish(client, ["keep", "new"])
        self.assertEqual(client.items, client.original)
        self.assertEqual(client.adds, [["new"]])
        self.assertTrue(client.removes)
        self.assertTrue(all(item["setVideoId"].startswith("added-") for batch in client.removes for item in batch))
        with hype_db.connect(self.db, read_only=True) as conn:
            row = conn.execute("SELECT update_run_id,status FROM playlist_update_runs").fetchone()
        run = hype_db.get_playlist_update_run(self.db, row["update_run_id"], read_only=True)
        self.assertEqual(run["status"], "restored")
        self.assertEqual(run["publication_mode"], "full")

    def test_final_partial_fallback_cannot_omit_missing_metadata(self):
        client = Playlist(["keep", "alias"])
        evidence = Mock()
        result = sync._publish_without_unverified_substitutions(client, "fixture", ["keep", "song"],
            deepcopy(client.items), {"matches": False, "differences": [{"accepted": False, "reason": "metadata_error"}]},
            evidence=evidence)
        self.assertIsNone(result)
        self.assertEqual(client.timeline, [])
        evidence.assert_not_called()

    def test_artist_exclusion_needs_two_valid_queues_and_verified_replacement(self):
        client = Playlist([])
        client.canonical["actual"] = "old"
        watch = client.get_watch_playlist
        missing = watch("another")
        for first, second in [(missing, watch("old")), ({"tracks": []}, missing),
                              ({"tracks": [{}]}, missing), (missing, {"tracks": watch("old")["tracks"] * 2}),
                              (missing, requests.HTTPError("429")), (missing, requests.HTTPError("503"))]:
            with self.subTest(first=first, second=second):
                def queue(videoId):
                    if videoId == "old":
                        if isinstance(second, Exception):
                            raise second
                        return second
                    return watch(videoId)
                ko, en = Mock(wraps=client), Mock(wraps=client)
                ko.get_watch_playlist.side_effect = lambda videoId: first if videoId == "old" else watch(videoId)
                en.get_watch_playlist.side_effect = queue
                with patch.object(sync, "make_ytmusic", side_effect=[ko, en]):
                    result = sync._compare_playlist_video_ids(client, ["old"], ["actual"])
                self.assertEqual(result["differences"][0]["reason"], "metadata_error")
        with patch.object(sync, "make_ytmusic", return_value=client), \
                patch.object(client, "get_watch_playlist", return_value=missing):
            result = sync._compare_playlist_video_ids(client, ["old"], ["actual"])
        self.assertEqual(result["differences"][0]["reason"], "metadata_error")

    def test_late_artist_exclusion_requires_the_requested_add_receipt(self):
        client = Playlist(["keep", "replacement"])
        row = {"position": 2, "reason": "requested_artist_identity_unavailable", "accepted": False,
               "expected_id": "old", "actual_id": "replacement"}
        for receipts in ({}, {"original-1": "different"}):
            self.assertIsNone(sync._publish_without_unverified_substitutions(
                client, "fixture", ["keep", "old"], client.items, {"differences": [row]},
                evidence=Mock(), added_slots=receipts))
        self.assertEqual(client.timeline, [])
        result = sync._publish_without_unverified_substitutions(
            client, "fixture", ["keep", "old"], client.items, {"differences": [row]},
            evidence=Mock(return_value={"seq": 1}), added_slots={"original-1": "old"})
        self.assertEqual(result[0], client.original[:1])

    def test_deletion_requires_explicit_provider_evidence_for_candidate(self):
        client = Mock()
        client.get_song.return_value = {"playabilityStatus": {"status": "UNPLAYABLE", "reason": "Video unavailable"}}
        reason = "This video is no longer available due to a copyright claim by Genie Music."
        def watch_page(message):
            renderer = {"subreason": {"runs": [{"text": message}]}}
            return "var ytInitialPlayerResponse = " + json.dumps({"playabilityStatus": {
                "status": "ERROR", "errorScreen": {"playerErrorMessageRenderer": renderer}}}) + ";"
        with patch.object(requests, "get") as fetch:
            for code, message, expected in [(200, reason, reason), (200, "Not available in your country", ""),
                                             (200, "Video unavailable", ""), (403, reason, "")]:
                fetch.return_value.status_code = code
                fetch.return_value.text = watch_page(message)
                self.assertEqual(sync._deleted_video_reason(client, "deleted"), expected)
            self.assertEqual(fetch.call_args.kwargs["params"]["v"], "deleted")
            client.get_song.return_value["videoDetails"] = {"videoId": "other"}
            self.assertEqual(sync._deleted_video_reason(client, "deleted"), "")

    def test_response_diagnostic_keeps_status_without_sensitive_content(self):
        response = requests.Response()
        response.status_code = 403
        response.url = "https://music.youtube.com/youtubei/v1/player?key=SECRET"
        response.headers["Content-Type"] = "text/html"
        response.headers["Set-Cookie"] = "SECRET"
        response._content = b"<html>SECRET</html>"
        with self.assertLogs(sync.LOG, level="WARNING") as logs:
            sync._log_ytmusic_response(response)
        output = " ".join(logs.output)
        self.assertIn("http=403", output)
        self.assertIn("json=False", output)
        self.assertNotIn("SECRET", output)

    def test_mutation_rejection_reports_status_and_reason_without_full_response(self):
        result = {"status": "STATUS_FAILED", "private": "SECRET", "actions": [{"addToToastAction": {
            "item": {"notificationActionRenderer": {"responseText": {"runs": [{"text": "Already in playlist"}]}}}}}]}
        with self.assertRaises(RuntimeError) as error:
            sync._require_playlist_mutation_success(result, "addition")
        self.assertIn("STATUS_FAILED", str(error.exception))
        self.assertIn("Already in playlist", str(error.exception))
        self.assertNotIn("SECRET", str(error.exception))


if __name__ == "__main__":
    unittest.main()
