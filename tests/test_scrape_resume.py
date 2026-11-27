import copy
import io
import json
import unittest
from contextlib import ExitStack, redirect_stdout
from unittest.mock import Mock, patch

import bookmark_scraper as scraper


def page(ids, cursor=None, errors=False):
    entries = []
    for identifier in ids:
        raw = {"rest_id": identifier, "legacy": {
            "full_text": "Watch this https://t.co/example",
            "entities": {"urls": [{"url": "https://t.co/example", "expanded_url": "https://example.org/post"}]},
            "extended_entities": {"media": [{"type":"video"}, {"type":"photo", "media_url_https":"https://example.org/img.jpg"}]},
        }}
        item = {"itemType":"TimelineTweet", "tweet_results":{"result":raw}}
        entries.append({"entryId": "tweet-" + identifier, "content": {"entryType":"TimelineTimelineItem","itemContent":item}})
    if cursor:
        entries.append({"content":{"entryType":"TimelineTimelineCursor","cursorType":"Bottom","value":cursor}})
    body = {"data":{"bookmark_timeline_v2":{"timeline":{"instructions":[{"type":"TimelineAddEntries","entries":entries}]}}}}
    if errors:
        body["errors"] = [{"message":"Partial response"}]
    return response(body)


def response(body, status=200):
    result = Mock(status_code=status)
    result.json.return_value = body
    return result


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.saved = []
        self.stack.enter_context(patch.object(scraper, "save_progress", side_effect=lambda p: self.saved.append(copy.deepcopy(p))))
        for name in ("write_markdown", "repair_thread", "repair_entry_videos"):
            self.stack.enter_context(patch.object(scraper, name))
        self.image = self.stack.enter_context(patch.object(scraper, "repair_entry_images"))
        self.stack.enter_context(patch.object(scraper.time, "sleep"))
        self.stack.enter_context(patch.object(scraper, "MAX_BOOKMARKS", 100))
        self.log = self.stack.enter_context(redirect_stdout(io.StringIO()))

    def run_pages(self, progress, *responses):
        session = Mock()
        session.get.side_effect = responses
        scraper.scrape(session, "query", "user", progress)
        return [json.loads(call.kwargs["params"]["variables"]).get("cursor") for call in session.get.call_args_list]

    def test_entire_page_saved_before_expensive_work_restart_recovers_older_bookmarks(self):
        progress = {"entries": [{"id":"1","summary":"prior"}], "processed_ids":["1","3"], "cursor":None}
        self.image.side_effect = RuntimeError("interrupted")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.run_pages(progress, page(["4","3","3"], "page2"))
        recovered = self.saved[-1]
        self.assertEqual({"1","3","4"}, set(recovered["processed_ids"]))
        self.assertEqual(3,len(recovered["entries"]))
        for row in recovered["entries"][1:]:
            self.assertTrue(row["is_video"])
            self.assertEqual(["https://example.org/post"],row["expanded_urls"])
            self.assertEqual(["https://example.org/img.jpg"],row["post_image_urls"])
            self.assertTrue(scraper.videos_due(row))
            self.assertTrue(scraper.images_due(row))
            self.assertTrue(scraper.thread_due(row))
        self.image.side_effect = None
        calls = self.run_pages(recovered,page(["4","3"],"page2"),page(["2","1"],"page3"),page(["1"]))
        self.assertEqual([None,"page2","page3"],calls)
        self.assertEqual(["1","4","3","2"],[r["id"] for r in recovered["entries"]])
        self.assertEqual({"status":"complete","reason":"caught_up"},recovered["bookmark_scan"])
        self.assertEqual([None],self.run_pages(recovered,page(["4","3"],"page2")))

    def test_errors_are_explicit_and_bounded(self):
        for res,reason in ((response({},429),"http_429"),(response({},403),"http_403"),
                           (response({"data":None}),"timeline_missing"),(response({"errors":[{}]}),"timeline_missing")):
            with self.subTest(reason=reason):
                progress = {"entries":[],"processed_ids":[]}
                self.assertEqual([None],self.run_pages(progress,res))
                self.assertEqual(("partial",reason),(progress["bookmark_scan"]["status"],progress["bookmark_scan"]["reason"]))
        self.assertNotIn("caught up",self.log.getvalue().lower())

    def test_graphql_partial_with_continuation_preserves_available_rows(self):
        progress = {"entries":[],"processed_ids":[]}
        self.assertEqual([None,"older"],self.run_pages(progress,page(["2"],"older",True),page(["1"])))
        self.assertEqual(["2","1"],[r["id"] for r in progress["entries"]])
        self.assertEqual("graphql_errors",progress["bookmark_scan"]["reason"])
        self.assertEqual("partial",progress["bookmark_scan"]["status"])
        self.assertNotIn("caught up",self.log.getvalue().lower())

    def test_stale_saved_cursor_restarts_a_full_recovery_once(self):
        progress = {"entries":[{"id":"2"}],"processed_ids":["2"], "bookmark_scan":{
            "status":"partial","reason":"http_503","cursor":"stale","added_ids":["2"],"head_ids":["2"]}}
        self.assertEqual([None,"stale"],self.run_pages(progress,page(["2"],"valid"),response({},400)))
        self.assertTrue(progress["bookmark_scan"]["full_scan"])
        self.assertIsNone(progress["bookmark_scan"]["cursor"])
        self.assertEqual([None,"valid"],self.run_pages(progress,page(["2"],"valid"),page(["1"])))
        self.assertEqual("complete",progress["bookmark_scan"]["status"])
        self.assertEqual([None],self.run_pages(progress,page(["2"],"valid")))

    def test_interrupted_new_head_is_recovered_before_an_older_resume_cursor(self):
        progress = {"entries":[{"id":"1"},{"id":"2"}],"processed_ids":["1","2"],"bookmark_scan":{
            "status":"partial","reason":"http_503","cursor":"deep","added_ids":["2"],"head_ids":["2"]}}
        self.image.side_effect = RuntimeError("power loss")
        with self.assertRaises(RuntimeError):
            self.run_pages(progress,page(["7","6"],"newer-page"))
        self.image.side_effect = None
        restored = self.saved[-1]
        calls = self.run_pages(restored,page(["7","6"],"newer-page"),page(["5","4"],"head"),
                               page(["2"],"old-next"),page(["3","1"]))
        self.assertEqual([None,"newer-page","head","deep"],calls)
        self.assertEqual(set("1234567"),set(restored["processed_ids"]))

    def test_empty_continuation_page_is_followed(self):
        progress = {"entries":[],"processed_ids":[]}
        self.assertEqual([None,"older"],self.run_pages(progress,page([],"older"),page(["1"])))
        self.assertEqual(["1"],progress["processed_ids"])


if __name__ == "__main__":
    unittest.main()
