import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import bookmark_scraper as scraper


class ExportTests(unittest.TestCase):
    def test_article_image_extraction_ignores_page_chrome(self):
        markup = """
        <head><meta property="og:image" content="/hero.jpg"></head>
        <header><img src="/logo.png"></header>
        <article><img src="story.png"><img data-src="https://cdn.example/chart.webp"></article>
        """
        self.assertEqual(
            [
                "https://example.com/hero.jpg",
                "https://example.com/news/story.png",
                "https://cdn.example/chart.webp",
            ],
            scraper.extract_article_image_urls(markup, "https://example.com/news/post"),
        )

    def test_image_download_preserves_exact_bytes_and_hash(self):
        image_bytes = b"\x89PNG\r\n\x1a\nexact-image-bytes"

        class Response:
            url = "https://cdn.example/image.png"
            headers = {"Content-Type": "image/png", "Content-Length": str(len(image_bytes))}
            is_redirect = False
            is_permanent_redirect = False

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def raise_for_status(self):
                return None

            def close(self):
                return None

            def iter_content(self, _size):
                yield image_bytes

        with tempfile.TemporaryDirectory() as temp_dir, patch.object(
            scraper, "_is_public_http_url", return_value=True
        ), patch.object(scraper.requests, "get", return_value=Response()):
            asset = scraper.download_image(
                "https://cdn.example/image.png", Path(temp_dir), 1
            )
            self.assertIsNotNone(asset)
            path = Path(asset["local_path"])
            self.assertEqual(image_bytes, path.read_bytes())
            self.assertEqual(64, len(asset["sha256"]))

    def test_direct_text_wins_over_unrelated_enriched_content(self):
        entry = {
            "summary": "A complete guide to MCP",
            "full_text": "A complete guide to MCP",
            "articles": [{
                "url": "https://example.com",
                "content": "trader quant signals indicator win rate backtest order book market data",
            }],
            "author_replies": [],
        }
        self.assertEqual(("AI Tools & Prompts", 1), scraper.categorize_entry(entry))

    def test_enriched_fallback_requires_two_matches(self):
        one_match = {
            "summary": "Read this",
            "full_text": "Read this",
            "articles": [{"url": "https://example.com", "content": "qwen"}],
            "author_replies": [],
        }
        two_matches = {
            **one_match,
            "articles": [{"url": "https://example.com", "content": "qwen local llm"}],
        }
        self.assertEqual(("Other", 0), scraper.categorize_entry(one_match))
        self.assertEqual("AI Tools & Prompts", scraper.categorize_entry(two_matches)[0])

    def test_recategorize_other_does_not_change_established_categories(self):
        entries = [
            {"category": "Money/Finance", "score": 1, "summary": "qwen local llm"},
            {"category": "Other", "score": 0, "summary": "magnesium supplement"},
        ]
        self.assertEqual(1, scraper.recategorize_other(entries))
        self.assertEqual("Money/Finance", entries[0]["category"])
        self.assertEqual("Health & Wellness", entries[1]["category"])

    def test_exports_preserve_legacy_categories_and_markdown_outline(self):
        entries = [
            {
                "id": "1",
                "url": "https://x.com/example/status/1",
                "author": "example",
                "category": "Legacy/Custom Category",
                "score": 2,
                "is_video": True,
                "summary": "A readable | title",
                "full_text": "Post text\n\n# Scraped heading\n\n---\n\nUseful end.\n\n--- THREAD ---\n\nduplicate",
                "articles": [],
                "author_replies": [],
                "image_urls": [],
                "image_assets": [{
                    "url": "https://pbs.twimg.com/media/example.jpg",
                    "local_path": "bookmark_assets/1/01_example.jpg",
                    "sha256": "a" * 64,
                    "bytes": 10,
                    "content_type": "image/jpeg",
                    "source": "tweet",
                }],
            }
        ]

        old_md = scraper.OUTPUT_MD
        old_json = scraper.OUTPUT_JSON
        old_progress = scraper.PROGRESS_FILE
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                temp = Path(temp_dir)
                scraper.OUTPUT_MD = temp / "bookmarks_output.md"
                scraper.OUTPUT_JSON = temp / "bookmarks_output.json"
                scraper.PROGRESS_FILE = temp / "bookmarks_progress.json"

                with redirect_stdout(StringIO()):
                    scraper.write_markdown(entries)

                markdown = scraper.OUTPUT_MD.read_text(encoding="utf-8")
                export = json.loads(scraper.OUTPUT_JSON.read_text(encoding="utf-8"))

                headings = [line for line in markdown.splitlines() if line.startswith("#")]
                self.assertIn("# X Bookmarks — Knowledge Base", headings)
                self.assertIn("## Browse by category", headings)
                self.assertIn("## Video Watch List", headings)
                self.assertIn("## Legacy/Custom Category (1)", headings)
                self.assertIn("### Save date unknown", headings)
                self.assertNotIn("# Scraped heading", headings)
                self.assertIn("\\# Scraped heading", markdown)
                self.assertEqual(1, markdown.count("<details>"))
                self.assertEqual(1, markdown.count("</details>"))
                self.assertEqual(1, export["bookmark_count"])
                self.assertEqual("Legacy/Custom Category", export["categories"][0]["name"])
                self.assertIn("A readable \\| title", markdown)
                self.assertEqual("A readable | title", export["categories"][0]["bookmarks"][0]["title"])
                self.assertEqual("tweet", export["categories"][0]["bookmarks"][0]["image_assets"][0]["source"])
                self.assertIn("Saved images", markdown)
                self.assertIn("01_example.jpg", markdown)
                self.assertNotIn("duplicate", export["categories"][0]["bookmarks"][0]["post_text"])
        finally:
            scraper.OUTPUT_MD = old_md
            scraper.OUTPUT_JSON = old_json
            scraper.PROGRESS_FILE = old_progress


if __name__ == "__main__":
    unittest.main()
