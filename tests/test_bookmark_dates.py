import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import bookmark_scraper as scraper


def millis(timestamp):
    return int(datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc).timestamp() * 1000)


POST_MS = millis("2022-02-03T04:05:06")
POST_ID = str((POST_MS - 1288834974657) << 22)
SAVE_MS = millis("2023-04-05T06:07:08") + 123
SAVE_TIME = "2023-04-05T06:07:08.123Z"


def page(post_id, saved_ms, cursor=None):
    result = {"rest_id": post_id, "legacy": {"full_text": "Synthetic post"}}
    item = {"itemType": "TimelineTweet", "tweet_results": {"result": result}}
    entries = [{"entryId": f"tweet-{post_id}", "sortIndex": str(saved_ms << 20),
                "content": {"entryType": "TimelineTimelineItem", "itemContent": item}}]
    if cursor:
        entries.append({"content": {"entryType": "TimelineTimelineCursor",
                                    "cursorType": "Bottom", "value": cursor}})
    timeline = {"instructions": [{"type": "TimelineAddEntries", "entries": entries}]}
    response = Mock(status_code=200)
    response.json.return_value = {"data": {"bookmark_timeline_v2": {"timeline": timeline}}}
    return response


class BookmarkDateTests(unittest.TestCase):
    def test_timestamp_formats_and_invalid_dates(self):
        for shift in (18, 20):
            with self.subTest(shift=shift):
                self.assertEqual(SAVE_TIME, scraper._bookmark_time(str((SAVE_MS << shift) + 19), POST_ID))
        for index in (None, "bad", str((POST_MS - 1000) << 20), str(millis("2100-01-01") << 20)):
            with self.subTest(index=index):
                self.assertIsNone(scraper._bookmark_time(index, POST_ID))

    def test_caught_up_and_backfill_preserve_existing_records(self):
        second_id = str(int(POST_ID) + 1)
        for backfill in (False, True):
            with self.subTest(backfill=backfill):
                records = [{"id": POST_ID, "bookmarked_at": "2022-02-05T00:00:00.000Z",
                            "summary": "Original first", "category": "Topic"},
                           {"id": second_id, "summary": "Original second", "category": "Topic"}]
                progress = {"entries": records, "processed_ids": [POST_ID, second_id], "cursor": None}
                session = Mock()
                session.get.side_effect = [page(POST_ID, SAVE_MS, "older"),
                                           page(second_id, SAVE_MS - 86400000)]
                with patch.object(scraper, "save_progress"), patch.object(scraper, "write_markdown"), \
                     patch.object(scraper.time, "sleep"), patch.object(scraper, "fetch_article") as fetch:
                    options = {"backfill_dates": True} if backfill else {}
                    scraper.scrape(session, "query", "user", progress, **options)
                fetch.assert_not_called()
                self.assertEqual(2 if backfill else 1, session.get.call_count)
                self.assertEqual([POST_ID, second_id], [row["id"] for row in progress["entries"]])
                self.assertEqual(["Original first", "Original second"], [r["summary"] for r in progress["entries"]])
                self.assertEqual(["Topic", "Topic"], [row["category"] for row in progress["entries"]])
                self.assertEqual(SAVE_TIME, progress["entries"][0]["bookmarked_at"])
                expected = "2023-04-04T06:07:08.123Z" if backfill else None
                self.assertEqual(expected, progress["entries"][1].get("bookmarked_at"))
                if backfill:
                    params = session.get.call_args.kwargs["params"]
                    self.assertEqual("older", json.loads(params["variables"])["cursor"])

    def test_exports_order_each_topic_and_link_days_to_topics(self):
        rows = []
        for title, local in [("Missing", None), ("Earlier", "2023-04-04T12:00:00"),
                             ("Morning", "2023-04-05T08:00:00"), ("Latest", "2023-04-05T12:00:00")]:
            stamp = (datetime.fromisoformat(local).astimezone(timezone.utc)
                     .isoformat(timespec="milliseconds").replace("+00:00", "Z")) if local else None
            rows.append({"id": str(len(rows) + 1), "author": "example", "url": "https://example.com",
                         "category": "Topic", "summary": title, "full_text": title, "bookmarked_at": stamp})
        with tempfile.TemporaryDirectory() as temp:
            md, data = Path(temp) / "export.md", Path(temp) / "export.json"
            with patch.object(scraper, "OUTPUT_MD", md), patch.object(scraper, "OUTPUT_JSON", data):
                scraper.write_markdown(rows)
            markdown = md.read_text(encoding="utf-8")
            bookmarks = json.loads(data.read_text(encoding="utf-8"))["categories"][0]["bookmarks"]
        index, topic = markdown.split("## Topic (4)", 1)
        for day in ("2023-04-05", "2023-04-04"):
            self.assertIn(f"](#category-topic-{day})", index)
            self.assertIn(f'id="category-topic-{day}"', topic)
        markers = ["### 2023-04-05", "Latest", "Morning", "### 2023-04-04",
                   "Earlier", "### Save date unknown", "Missing"]
        positions = [topic.index(marker) for marker in markers]
        self.assertEqual(sorted(positions), positions)
        dates = {item["title"]: item["bookmarked_at"] for item in bookmarks}
        self.assertEqual({r["summary"]: r["bookmarked_at"] for r in rows}, dates)
