import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bookmark_images as images
import bookmark_scraper as scraper


class ImageGapTests(unittest.TestCase):
    def test_sources_include_reply_only_and_quoted_photos(self):
        focal = {"legacy": {"extended_entities": {"media": [{"type": "photo", "media_url_https": "photo"}]}},
                 "quoted_status_result": {"result": {"legacy": {"entities": {"media": [
                     {"type": "photo", "media_url_https": "quoted"}]}}}},
                 "article": {"article_results": {"result": {"cover_media": {"media_info": {
                     "__typename": "ApiImage", "original_img_url": "cover"}}}}}}
        self.assertEqual(["photo", "cover", "quoted"], images.attached_photo_urls(focal))
        entry = {"post_image_urls": ["photo"], "image_urls": ["photo"],
                 "author_replies": [{"image_urls": ["photo", "reply"]}]}
        self.assertEqual([("photo", "tweet"), ("reply", "author_thread")],
                         [(s["url"], s["source"]) for s in images.source_list(entry)])

    def test_retry_and_unavailable_and_decorations_are_distinct(self):
        def download(url, _target, _index, _ref, *, failure):
            if url.endswith("gone"):
                failure.update(status="unavailable", reason="http_404")
            else:
                failure.update(status="retry", reason="http_429")
        badge = "https://camo.githubusercontent.com/key/" + b"https://img.shields.io/badge/test-gray".hex()
        entry = {"id": "one", "image_urls": ["https://example.test/gone", "https://example.test/limited"],
                 "articles": [{"image_urls": [badge]}]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(images.time, "time", return_value=1000):
            args = dict(base=Path(tmp), target=Path(tmp), download=download)
            self.assertEqual((2, 0), images.repair_files(entry, **args))
            self.assertEqual((0, 0), images.repair_files(entry, **args))
            self.assertEqual("excluded", entry["image_issues"][badge]["status"])
            self.assertEqual("unavailable", entry["image_issues"][entry["image_urls"][0]]["status"])
            self.assertGreater(entry["image_issues"][entry["image_urls"][1]]["retry_at"], 1000)

    def test_failed_refresh_keeps_images_and_legacy_empty_scans_are_retried(self):
        page = {"url": "https://example.test/page", "image_urls": ["old"], "image_scan_status": "retry"}
        def failed(url, *, failure):
            failure.update(status="retry", reason="http_503")
            return url, "", []
        images.repair_article(page, failed)
        self.assertEqual(["old"], page["image_urls"])
        self.assertFalse(page["image_scan_complete"])
        self.assertFalse(images.article_due(page))
        self.assertEqual("http_503", page["image_scan_reason"])
        old = {"url": page["url"], "image_scan_complete": True, "content": "", "image_urls": []}
        self.assertEqual(1, images.repair_article(old, lambda url, **_: (url, "text", [])))
        self.assertTrue(old["image_scan_complete"])
        known = {"url": page["url"], "image_scan_complete": True, "image_urls": ["photo"]}
        fetch = Mock()
        self.assertEqual(0, images.repair_article(known, fetch))
        fetch.assert_not_called()

    def test_successful_retry_replaces_a_saved_block_page(self):
        article = {"url": "https://example.test/article", "content": "Access denied",
                   "image_scan_status": "retry", "image_urls": ["old"]}
        images.repair_article(article, lambda url, **_: (url, "The full article text.", ["new"]))
        self.assertEqual("The full article text.", article["content"])
        self.assertEqual(["old", "new"], article["image_urls"])
        self.assertEqual("checked", article["image_scan_status"])

    def test_navigation_and_placeholder_are_skipped(self):
        html = '<main><nav><img src="/button.png"></nav><img src="/blank" data-src="/photo.jpg"></main>'
        self.assertEqual(["https://example.test/photo.jpg"], scraper.extract_article_image_urls(html, "https://example.test"))

    def test_verify_catches_same_size_corruption(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.png"
            path.write_bytes(b"bad")
            record = {"local_path": path.name, "bytes": 3, "sha256": hashlib.sha256(b"new").hexdigest()}
            self.assertFalse(images.valid_asset(record, Path(tmp), verify=True))

    def test_redirect_is_checked_before_following(self):
        redirect = Mock(is_redirect=True, headers={"Location": "http://127.0.0.1/file"})
        with patch.object(images.requests, "get", return_value=redirect) as get:
            with self.assertRaises(images.FetchError):
                images.public_response("https://example.test", allow_url=lambda url: url.startswith("https://"),
                                       timeout=5, headers={})
            self.assertEqual(1, get.call_count)
            redirect.close.assert_called_once()
