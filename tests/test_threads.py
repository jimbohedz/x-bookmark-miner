import json
import unittest
from unittest.mock import Mock, patch

import bookmark_scraper as scraper


def tweet(identifier, parent="", user="10", handle="writer", root="100", **overrides):
    legacy = {"full_text": f"post {identifier}", "in_reply_to_status_id_str": parent,
              "user_id_str": user, "conversation_id_str": root, **overrides}
    raw = {"rest_id": identifier, "core": {"user_results": {"result": {
        "rest_id": user, "core": {"screen_name": handle}}}}, "legacy": legacy}
    return {"entryId": f"tweet-{identifier}", "content": {"entryType": "TimelineTimelineItem",
            "itemContent": {"itemType": "TimelineTweet", "tweet_results": {"result": raw}}}}


def page(entries=None, modules=None):
    instructions = [{"type": "TimelineAddEntries", "entries": entries or []}]
    if modules is not None:
        instructions.append({"type": "TimelineAddToModule", "moduleItems": modules})
    instructions.append({"type": "TimelineTerminateTimeline"})
    response = Mock(status_code=200, headers={})
    response.json.return_value = {"data": {"threaded_conversation_with_injections_v2": {
        "instructions": instructions}}}
    return response


def more(value="next"):
    return {"entryId": "cursor-showmore", "item": {"itemContent": {
        "itemType": "TimelineTimelineCursor", "cursorType": "ShowMoreThreads", "value": value}}}


class ThreadTests(unittest.TestCase):
    def test_uncapped_author_posts_reader_questions_pagination_and_resume(self):
        entry = {"id": "100", "author": "writer", "author_replies": []}
        head = tweet("100", reply_count=1, entities={"urls": [{"expanded_url": "https://example.org/main"}]})
        direct = [tweet(str(i), str(i-1)) for i in range(101,108)]
        reader = tweet("109", "104", user="20", handle="reader")
        unrelated = tweet("299", "298", root="298")
        mod = {"entryId": "conversationthread-100", "content": {"items": [more()]}}
        end = tweet("110", "109", handle="newname", extended_entities={"media": [
            {"type": "photo", "media_url_https": "https://example.org/image.png"}, {"type": "video"}]})
        quoted = {"entryId": "tweet-110", "item": {"itemContent": end["content"]["itemContent"]}}
        session = Mock()
        session.get.side_effect = [page([head, *direct, reader, unrelated, mod]), page(modules=[quoted])]
        first = scraper.repair_thread(session, "qid", entry, max_pages=1)
        self.assertEqual(("partial", "page_budget"), (first["status"], first["reason"]))
        self.assertEqual(7, len(entry["author_replies"]))
        self.assertEqual(["https://example.org/main"], entry["expanded_urls"])
        # Process restarts with only the checkpoint from disk.
        entry = json.loads(json.dumps(entry))
        second = scraper.repair_thread(session, "qid", entry, max_pages=1)
        self.assertEqual("complete", second["status"])
        self.assertNotIn("resume", second)
        rows = entry["author_replies"]
        self.assertEqual([str(i) for i in range(101,108)] + ["110"], [r["id"] for r in rows])
        self.assertTrue(rows[-1]["is_video"])
        self.assertIn("https://example.org/image.png", rows[-1]["image_urls"])
        self.assertEqual("next", json.loads(session.get.call_args.kwargs["params"]["variables"])["cursor"])

    def test_root_and_ancestors_for_mid_thread_bookmark(self):
        focal = tweet("102", "101", reply_count=0)
        root = tweet("100")
        session = Mock()
        session.get.side_effect = [page([root, tweet("101", "100"), focal]),
                                   page([root, tweet("103", "100")])]
        entry = {"id": "102", "author": "writer"}
        self.assertEqual("complete", scraper.repair_thread(session, "qid", entry)["status"])
        self.assertEqual(["100", "101", "103"], [r["id"] for r in entry["author_replies"]])
        self.assertEqual("100", json.loads(session.get.call_args.kwargs["params"]["variables"])["focalTweetId"])

    def test_mid_thread_inside_another_authors_conversation(self):
        entry = {"id": "102", "author": "writer"}
        session = Mock()
        session.get.return_value = page([tweet("100", user="30", handle="owner"), tweet("102", "100"),
                                         tweet("103", "100"), tweet("104", "102", user="40", handle="reader"),
                                         tweet("105", "104")])
        self.assertEqual("complete", scraper.repair_thread(session, "qid", entry)["status"])
        self.assertEqual(["105"], [r["id"] for r in entry["author_replies"]])
        self.assertEqual(1, session.get.call_count)

    def test_429_preserves_saved_replies_and_honors_reset(self):
        entry = {"id": "100", "author": "writer", "author_replies": [{"id": "101", "text": "saved"}]}
        session = Mock()
        session.get.return_value = Mock(status_code=429, headers={"x-rate-limit-reset": "1900000000"})
        scan = scraper.repair_thread(session, "qid", entry)
        self.assertEqual(("partial","rate_limited"), (scan["status"],scan["reason"]))
        self.assertFalse(scraper.thread_due(entry, now=1800000000))
        self.assertEqual("saved", entry["author_replies"][0]["text"])
        self.assertEqual(scan["retry_after"], scraper.repair_thread(session, "qid", entry)["retry_after"])
        session.get.assert_called_once()

    def test_successful_scan_with_zero_replies_skips_generic_cursor(self):
        entry = {"id": "100", "author": "writer", "author_replies": []}
        session = Mock()
        session.get.return_value = page([tweet("100", reply_count=0), {
            "entryId": "cursor-bottom", "content": {"cursorType": "Bottom", "value": "cursor"}}])
        self.assertEqual("complete", scraper.repair_thread(session,"qid",entry)["status"])
        self.assertEqual([], entry["author_replies"])
        session.get.assert_called_once()

    def test_recheck_legacy_empty_list_and_never_treat_missing_timeline_as_empty_thread(self):
        entry = {"id":"100", "author":"writer", "author_replies":[]}
        session = Mock()
        session.get.return_value = page([tweet("100", reply_count=12), tweet("101", "100", user="20", handle="reader")])
        scan = scraper.repair_thread(session, "qid", entry)
        self.assertEqual(("partial", "additional_replies_not_visible"), (scan["status"], scan["reason"]))

    def test_daily_repair_updates_stale_search_thread_and_preserves_old_video_suffix(self):
        entry = {"id": "100", "author": "writer", "full_text":
                 "Root\n\n--- THREAD ---\n\nold text\n\n--- VIDEO TRANSCRIPT ---\n\nsaved transcript"}
        session = Mock()
        session.get.return_value = page([tweet("100"), tweet("101", "100", full_text="new text")])
        scraper.repair_thread(session, "qid", entry)
        self.assertEqual("Root\n\n--- THREAD ---\n\n[1/1] new text\n\n--- VIDEO TRANSCRIPT ---\n\nsaved transcript",
                         entry["full_text"])
        stable = entry["full_text"]
        scraper.repair_thread(session, "qid", entry)
        self.assertIs(entry["full_text"], stable)

    def test_source_gap_backs_off_after_an_unchanged_recheck(self):
        entry = {"id":"100", "author":"writer", "author_replies":[]}
        session = Mock()
        session.get.return_value = page([tweet("100", reply_count=2)])
        with patch("bookmark_threads.time.time", return_value=1800000000):
            first = scraper.repair_thread(session, "qid", entry)
            second = scraper.repair_thread(session, "qid", entry)
        self.assertEqual("additional_replies_not_visible", first["reason"])
        self.assertEqual(86400, first["retry_after"]-1800000000)
        self.assertEqual(7*86400, second["retry_after"]-1800000000)

    def test_bulk_repair_writes_and_resumes_page_cursor_between_runs(self):
        def continuation(token, post):
            return page([post, {"entryId": "module", "content": {"items": [more(token)]}}])
        session = Mock()
        session.get.side_effect = [
            continuation("p2", tweet("100")), continuation("p3", tweet("101","100")),
            continuation("p4", tweet("102","101")), continuation("p5", tweet("103","102")),
            page([tweet("104","103")])]
        snapshots = []
        progress = {"entries": [{"id":"100","author":"writer","full_text":"Root"}]}
        with patch.object(scraper,"save_progress",side_effect=lambda p: snapshots.append(json.dumps(p))), \
             patch.object(scraper.time,"sleep"):
            scraper.rescrape_replies(session,"qid",progress,limit=1)
            self.assertEqual([["100","p5"]],json.loads(snapshots[-1])["entries"][0]["thread_scan"]["resume"]["pending"])
            restored = json.loads(snapshots[-1])
            scraper.rescrape_replies(session,"qid",restored,limit=1)
            self.assertEqual("complete",restored["entries"][0]["thread_scan"]["status"])
            self.assertEqual("p5",json.loads(session.get.call_args.kwargs["params"]["variables"])["cursor"])
            self.assertIn("post 104",restored["entries"][0]["full_text"])

    def test_legacy_empty_list_is_due_on_malformed_response(self):
        entry = {"id":"100", "author":"writer", "author_replies":[]}
        session = Mock()
        session.get.return_value = Mock(status_code=200)
        session.get.return_value.json.return_value = {"errors":[{"message":"Unavailable"}]}
        with patch.object(scraper, "save_progress"), patch.object(scraper.time, "sleep"):
            _, tried, found = scraper.rescrape_replies(session,"qid",{"entries":[entry]})
        self.assertEqual((1,0), (tried, found))
        self.assertEqual("timeline_missing", entry["thread_scan"]["reason"])


if __name__ == "__main__":
    unittest.main()
