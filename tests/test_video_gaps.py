import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bookmark_videos as videos


class VideoGapTests(unittest.TestCase):
    key = "abcdefghijk"

    def test_supported_youtube_links_and_foreign_hosts(self):
        for url in ["https://youtu.be/abcdefghijk?t=4", "https://m.youtube.com/watch?t=2&v=abcdefghijk",
                    "https://youtube.com/shorts/abcdefghijk", "https://www.youtube-nocookie.com/embed/abcdefghijk",
                    "https://www.youtube.com/live/abcdefghijk?feature=share"]:
            self.assertEqual(self.key, videos.youtube_id(url))
        for url in ["https://notyoutube.com/watch?v=abcdefghijk", "https://youtube.com/@creator",
                    "https://foreign.test/?v=abcdefghijk", "https://youtube.com/watch?v=short"]:
            self.assertEqual("", videos.youtube_id(url))

    def test_current_and_historical_caption_api(self):
        track = Mock(language_code="de", is_generated=False)
        for rows in ([{"text": "caption &amp; words"}], [SimpleNamespace(text="caption &amp; words")]):
            track.fetch.return_value = rows
            for api in [type("Modern", (), {"list": lambda self, key: [track]}),
                        type("Legacy", (), {"list_transcripts": staticmethod(lambda key: [track])})]:
                result = videos.read_captions(self.key, api)
                self.assertEqual("caption & words", videos.caption_text(result))
                self.assertEqual("youtube:manual:de", result["transcript_source"])

    def test_footer_is_never_exported_as_captions(self):
        row = {"url": "https://youtu.be/abcdefghijk", "content": "About Press Copyright"}
        entry = {"articles": [row], "author_replies": [{"expanded_urls": ["https://youtu.be/abcdefghijk"]}]}
        self.assertEqual("", videos.public_article(row)["content"])
        with patch.object(videos, "fetch_captions", return_value={"transcript_status": "captions_disabled"}) as fetch:
            transcribe = Mock(return_value=("", None, "download_failed"))
            self.assertEqual((1, 0), videos.repair(entry, {}, transcribe, checkpoint=Mock()))
            transcribe.assert_called_once()
            self.assertEqual([], list(videos.targets(entry)))
        fetch.assert_called_once_with(self.key)
        self.assertEqual("About Press Copyright", row["legacy_unverified_content"])
        self.assertNotIn("legacy_unverified_content", videos.public_article(row))
        self.assertEqual("", row["content"])

    def test_partial_repair_gif_and_reply_keep_checkpoint_and_limit(self):
        old = "old ... [truncated at 50K chars]"
        entry = {"is_video": True, "url": "https://x.com/a/status/1", "video_transcript": old,
                 "full_text": "message\n\n--- VIDEO TRANSCRIPT ---\n\n" + old,
                 "author_replies": [{"is_video": True, "video_media_type": "animated_gif"},
                                    {"is_video": True, "url": "https://x.com/a/status/3"}]}
        real = "w" * 60000
        transcribe = Mock(return_value=(real, "model", "ok"))
        checkpoint = Mock()
        models = {}
        self.assertEqual((2, 1), videos.repair(entry, models, transcribe, limit=2, checkpoint=checkpoint))
        self.assertTrue(entry["full_text"].endswith(real))
        self.assertEqual("silent_animation", videos.native_status(entry["author_replies"][0]))
        self.assertEqual(2, checkpoint.call_count)
        self.assertEqual((1, 1), videos.repair(entry, models, transcribe))
        transcribe.assert_called_with("https://x.com/a/status/3", "model")
        self.assertEqual([], list(videos.targets(entry)))

    def test_unconfirmed_and_capped_cases(self):
        row = {"is_video": True, "url": "x", "video_transcript_status": "no_audio"}
        self.assertTrue(list(videos.targets(row)))
        row["video_transcript_status"] = "duration_too_long:1801s"
        self.assertFalse(list(videos.targets(row, max_seconds=1800)))
        self.assertTrue(list(videos.targets(row, max_seconds=1801)))
        row["video_transcript_status"] = "confirmed_no_audio"
        self.assertFalse(list(videos.targets(row, retry=True)))

    def test_new_link_found_in_reply_and_promoted_only_with_source(self):
        row = {"author_replies": [{"text": "video https://youtu.be/abcdefghijk"}]}
        result = {"transcript_text": "real captions", "transcript_status": "ok",
                  "transcript_source": "youtube:automatic:fr"}
        with patch.object(videos, "fetch_captions", return_value=result):
            self.assertEqual((1, 1), videos.repair(row, {}, Mock()))
        self.assertEqual("real captions", videos.public_article(row["articles"][0])["content"])
        self.assertFalse(list(videos.targets(row)))

    def test_audio_fallback_and_access_denial(self):
        for status in ("no_captions", "request_blocked"):
            entry = {"articles": [{"url": "https://youtu.be/abcdefghijk"}]}
            audio = Mock(return_value=("spoken words", "model", "ok"))
            with patch.object(videos, "fetch_captions", return_value={"transcript_status": status}):
                videos.repair(entry, {}, audio)
            if status == "no_captions":
                self.assertEqual("whisper:public_youtube_audio", entry["articles"][0]["transcript_source"])
                self.assertEqual("spoken words", entry["articles"][0]["content"])
            else:
                audio.assert_not_called()

    def test_unplayable_listing_and_alternate_tracks(self):
        api = Mock()
        api.return_value.list.side_effect = type("VideoUnplayable", (Exception,), {})()
        self.assertEqual("video_unplayable", videos.read_captions(self.key, api)["transcript_status"])
        first = Mock(language_code="en", is_generated=False)
        second = Mock(language_code="de", is_generated=False)
        api.return_value.list.side_effect = None
        api.return_value.list.return_value = [first, second]
        first.fetch.return_value = [{}]
        second.fetch.return_value = [{"text": "alternate captions"}]
        self.assertEqual("alternate captions", videos.read_captions(self.key, api)["transcript_text"])
        for code, status in ((403, "access_denied"), (429, "rate_limited")):
            denied = Exception()
            denied.response = SimpleNamespace(status_code=code)
            first.fetch.side_effect = denied
            second.fetch.reset_mock()
            self.assertEqual(status, videos.read_captions(self.key, api)["transcript_status"])
            second.fetch.assert_not_called()
