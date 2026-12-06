import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ytmusic_playlist_sync as matching
from artist_alias_candidates import extract_candidates


class VerifiedArtistTests(unittest.TestCase):
    def setUp(self):
        self.source = matching.SourceTrack(1, "Higher Love", "투모로우바이투게더", album="PERFECT STORM")
        self.credit = {"name": "TOMORROW X TOGETHER", "id": "UCdeb5b3bAxn1OXXFFeuCaHg"}
        self.song = {
            "resultType": "song", "videoId": "4FSvEWTOYGY", "title": self.source.title,
            "artists": [self.credit], "album": {"name": self.source.album},
        }

    def test_real_solo_group_is_one_artist_even_with_x_in_its_name(self):
        score = matching.score_result(self.source, self.song)
        self.assertEqual(score, (1.0, 1.0, 1.0, 1.0))
        with patch.dict(matching.ALIASES.solo_artists, clear=True):
            self.assertLess(matching.score_result(self.source, self.song)[0], 0.6)

    def test_alias_does_not_rescue_wrong_or_incomplete_credits_or_versions(self):
        for changes in (
            {"artists": [{**self.credit, "id": "another-channel"}]},
            {"artists": [{**self.credit, "id": None}]},
            {"artists": [self.credit, {"name": "Guest"}]},
            {"album_track_credits": None},
            {"album_track_credits": [self.credit, {"name": "Guest"}]},
            {"title": "Higher Love (feat. Guest)"},
            {"title": "Higher Love (Cover)"},
        ):
            with self.subTest(changes=changes):
                score = matching.score_result(self.source, {**self.song, **changes}, require_verified_artist=True)
                self.assertLess(score[0], 0.6)

    def test_unknown_young_b_and_collaborations_do_not_activate_the_rule(self):
        for name in ("Young B", "Panda Gomm, 양홍원", "TXT", "투모로우바이투게더 (feat. Guest)"):
            with self.subTest(name=name):
                self.assertIsNone(matching.ALIASES.solo_artist(matching.SourceTrack(1, "Song", name), None))
        young = matching.SourceTrack(1, "Thread", "Young B", service="apple", song_id="1573192794")
        self.assertIsNotNone(matching.ALIASES.solo_artist(young, None))
        self.assertIsNone(matching.ALIASES.solo_artist(young, matching.SourceTrack(1, "실", "Other")))

    def test_last_query_requires_a_verified_channel_even_with_an_exact_display_name(self):
        alias_query = "Higher Love TOMORROW X TOGETHER"
        for channel, expected in ((None, None), ("another-channel", None), (self.credit["id"], "4FSvEWTOYGY")):
            client = Mock()
            result = {**self.song, "artists": [{**self.credit, "id": channel}]}
            client.search.side_effect = lambda q, **kwargs: [result] if q == alias_query else []
            with self.subTest(channel=channel), patch.object(matching.time, "sleep"), \
                    patch.object(matching, "resolve_bilingual_song", return_value={}), \
                    patch.object(matching, "resolve_bilingual_artist", return_value=[]):
                match = matching.search_youtube_music(client, self.source, None, min_score=.6,
                                                      min_title_score=.65, min_artist_score=.55, limit=25)
                self.assertEqual(match.video_id, expected)
                queries = list(dict.fromkeys(call.args[0] for call in client.search.call_args_list))
                self.assertEqual(queries, matching.search_queries_for_track(self.source, None) + [alias_query])

    def test_reviewed_configuration_rejects_collisions_but_preserves_overrides(self):
        policy = json.loads((Path(matching.__file__).parent / "matching_alias.json").read_text())
        policy["verified_single_artists"].append(policy["verified_single_artists"][0])
        policy["overrides"] = {"Test|Artist": "manual"}
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "policy.json"
            config.write_text(json.dumps(policy))
            with self.assertLogs(matching.LOG, level="WARNING"):
                aliases = matching.AliasManager(config)
        self.assertFalse(aliases.solo_artists)
        self.assertEqual(aliases.overrides["test|artist"], "manual")

    def test_later_search_can_supply_a_missing_channel_for_the_same_video(self):
        first = {**self.song, "artists": [{**self.credit, "id": None}]}
        def lookup(_client, query, _limit, **kwargs):
            return [self.song if query.endswith(self.credit["name"]) else first]

        with patch.object(matching, "search_ytmusic_songs", side_effect=lookup), \
                patch.object(matching, "resolve_bilingual_song", return_value={}), \
                patch.object(matching, "resolve_bilingual_artist", return_value=[]), patch.object(matching.time, "sleep"):
            result = matching.search_youtube_music(Mock(), self.source, None, min_score=.6,
                                                   min_title_score=.65, min_artist_score=.55, limit=25)
        self.assertEqual(result.video_id, self.song["videoId"])

    def test_database_candidates_are_review_only_and_preserve_punctuation(self):
        row = {"service": "apple", "song_id": "1", "title_ko": "곡", "title_en": "Song",
               "artist_ko": "가수", "artist_en": "Artist+"}
        groups = extract_candidates([row, {**row, "song_id": "2", "artist_en": "ARTIST+"},
                                    {**row, "song_id": "3", "artist_en": "Artist"}])
        self.assertEqual(sorted(len(g["observations"]) for g in groups), [1, 2])
        self.assertNotIn("artist+", matching.ALIASES.solo_artists)


class FeaturedArtistTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.localized = self.enterContext(patch.object(matching, "resolve_bilingual_song", return_value={}))
        self.enterContext(patch.object(matching.time, "sleep"))

    def search(self, source, ko=None):
        return matching.search_youtube_music(self.client, source, ko, min_score=.6,
                                             min_title_score=.65, min_artist_score=.55, limit=25)

    def test_chart_tracks_select_the_expected_recording_in_either_order(self):
        cases = [
            ("Love is Blind", "Jung Kook", "Jung Kook of BTS", "Jimin of BTS", "CODE KUNST",
             ["CODE KUNST", "Jung Kook"], "Prankstar", "Prankstar", "12s3TIigzeI", .70),
            ("Yes or No", "HUH YUNJIN & Crush", "HUH YUNJIN of LE SSERAFIM & Crush",
             "HUH YUNJIN of LE SSERAFIM", "GroovyRoom", ["GroovyRoom"],
             "Yes or No (feat. HUH YUNJIN & Crush) - Single", "Yes or No", "59DAuFD9D0U", 1.0),
            ("Skrr", "지젤 of aespa", "지젤", "다른 가수", "김하온 (HAON)", ["김하온"],
             "Skrr (feat. 지젤 of aespa)", "Skrr", "Yc4gp6oeN7k", 1.0),
        ]
        for title, guest, yt_guest, other, artist, yt_artists, album, yt_album, video_id, expected in cases:
            source = matching.SourceTrack(1, f"{title} (feat. {guest})", artist, album=album)
            song = {"videoId": video_id, "resultType": "song", "title": f"{title} (feat. {yt_guest})",
                    "artists": [{"name": a} for a in yt_artists], "album": {"name": yt_album}}
            rival = dict(song, videoId="rival", title=f"{title} (feat. {other})")
            for order in ([rival, song], [song, rival]):
                with self.subTest(title=title, first=order[0]["videoId"]):
                    self.client.search.return_value = order
                    result = self.search(source)
                    self.assertEqual((result.video_id, result.score, result.title_score), (video_id, expected, 1.0))

    def test_credit_markers_separators_and_localized_title(self):
        source = matching.SourceTrack(1, "다른 언어", "Singer")
        ko = matching.SourceTrack(1, "Song of Tomorrow [with Guest, Crush]", "Singer")
        song = {"videoId": "practice", "title": "Song of Tomorrow ft. Crush & Guest OF New Group",
                "artists": [{"name": "Singer"}]}
        self.assertEqual(matching.score_result(ko, song)[:2], (1.0, 1.0))
        self.localized.return_value = {"title_ko": "Song of Tomorrow (featuring Guest  Of  New Group and Crush)"}
        self.assertEqual(matching.score_result(source, dict(song, title="Other language"), ko, self.client)[:2],
                         (1.0, 1.0))
        self.assertTrue(matching._matching_feature_affiliation(
            "곡 (Feat.새 가수 of 그룹; 다른 가수 OF 소속)", "곡 [ft.다른 가수, 새 가수]"))

    def test_mixed_search_finds_the_featured_track_on_the_matching_album(self):
        source = matching.SourceTrack(1, "Song of Tomorrow [with Guest, Crush]", "Singer", album="Release")
        artist = [{"name": "Singer"}]
        album = {"resultType": "album", "browseId": "release", "title": "Release", "artists": artist}
        track = {"videoId": "album-track", "title": "Song of Tomorrow ft. Crush & Guest OF New Group", "artists": artist}
        self.client.search.side_effect = lambda q, **kwargs: [] if kwargs.get("filter") else [album]
        self.client.get_album.return_value = dict(album, tracks=[track])
        result = self.search(source)
        self.assertEqual((result.video_id, result.score), ("album-track", 1.0))
        self.client.get_album.assert_called_once_with("release")

    def test_credit_correction_requires_complete_compatible_credits_and_same_recording(self):
        cases = [
            ("Song (feat. A & B)", "Song (feat. A of Group)"),
            ("Song (feat. A)", "Song (feat. B of Group)"),
            ("Song (feat. A of Red & B)", "Song (feat. A of Blue & B of Green)"),
            ("Song (feat. 김진호)", "Song (feat. Kim Jin Ho of SG Wannabe)"),
            ("Song of Tomorrow (feat. A)", "Song (feat. A of Group)"),
            ("Song", "Song (feat. A of Group)"),
            ("Song (feat. A)", "Song (feat. A of Group) (Live)"),
            ("Song (feat. A)", "Song feat. A of Group - Remix"),
            ("House of Cards", "House"),
            ("Song with A", "Song with A of Group"),
            ("Song (feat. Sofia)", "Song (feat. Sofia Office)"),
        ]
        for source, candidate in cases:
            with self.subTest(source=source, candidate=candidate):
                self.assertFalse(matching._matching_feature_affiliation(source, candidate))
        track = matching.SourceTrack(1, "Song (feat. A)", "Singer")
        song = {"title": "Song (feat. A of Group)", "artists": [{"name": "Unrelated"}]}
        self.assertLess(matching.score_result(track, song)[0], .6)
        self.assertLess(matching.score_result(track, dict(song, title=song["title"] + " (Instrumental)",
                                                         artists=[{"name": "Singer"}]))[0], .6)

    def test_same_video_with_conflicting_titles_within_and_across_queries(self):
        source = matching.SourceTrack(1, "Love is Blind (feat. Jung Kook)", "CODE KUNST", album="Prankstar")
        right = {"videoId": "12s3TIigzeI", "resultType": "song", "title": "Love is Blind (feat. Jung Kook of BTS)",
                 "artists": [{"name": "CODE KUNST"}, {"name": "Jung Kook"}], "album": {"name": "Prankstar"}}
        wrong = dict(right, title="Love is Blind (feat. Jimin of BTS)")
        for first, second in ((wrong, right), (right, wrong)):
            with self.subTest(first=first["title"]):
                self.client.search.return_value = [first, second]
                result = self.search(source)
                self.assertEqual((result.video_id, result.score), (right["videoId"], .70))
        self.client.search.return_value = [wrong, right, dict(wrong, videoId="two"), dict(wrong, videoId="three")]
        pool = matching.search_ytmusic_songs(self.client, "query", 4, track_title=source.title,
                                             track_artist=source.artist, track_album=source.album)
        self.assertEqual([r["videoId"] for r in pool[:3]], [right["videoId"], "two", "three"])
        with patch.object(matching, "search_queries_for_track", return_value=["first", "second"]):
            self.client.search.side_effect = lambda q, **kwargs: [right if q == "second" else wrong]
            result = self.search(source)
            self.assertEqual((result.video_id, result.score, result.query), (right["videoId"], .70, "second"))


if __name__ == "__main__":
    unittest.main()
