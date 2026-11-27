import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from requests.adapters import BaseAdapter

import bookmark_images
import bookmark_scraper as scraper


class RedirectAdapter(BaseAdapter):
    def __init__(self):
        self.sent = []

    def send(self, request, **kwargs):
        self.sent.append(request)
        response = requests.Response()
        response.url = request.url
        response.request = request
        response.status_code = 302
        response.headers["Location"] = "https://cdn.example/asset"
        response._content = b""
        response._content_consumed = True
        return response

    def close(self):
        pass


class RequestPrivacyTests(unittest.TestCase):
    def test_authenticated_redirect_stops_before_external_request(self):
        session = scraper.XSession()
        adapter = RedirectAdapter()
        session.mount("https://", adapter)
        session.headers["x-csrf-token"] = "test-only-token"
        with self.assertRaises(requests.exceptions.InvalidURL):
            session.get("https://x.com/i/bookmarks")
        self.assertEqual(["https://x.com/i/bookmarks"], [request.url for request in adapter.sent])
        self.assertEqual("test-only-token", adapter.sent[0].headers["x-csrf-token"])

    def test_bundle_fetch_uses_anonymous_requests(self):
        url = "https://abs.twimg.com/responsive-web/client-web/sample.js"
        session = Mock()
        session.get.return_value = Mock(status_code=200, text=f'<script src="{url}"></script>')
        bundle = Mock(status_code=200)
        bundle.raw.read.return_value = b'queryId:"abcdefghijklmnop",operationName:"Bookmarks"'
        with patch.object(scraper.requests, "get", return_value=bundle) as anonymous, redirect_stdout(io.StringIO()):
            self.assertEqual("abcdefghijklmnop", scraper.find_query_id(session))
        self.assertEqual(url, anonymous.call_args.args[0])
        self.assertNotIn("headers", anonymous.call_args.kwargs)
        self.assertNotIn("cookies", anonymous.call_args.kwargs)
        self.assertEqual(1, session.get.call_count)

    def test_cookie_values_stay_out_of_debug_output(self):
        value = "syntheticSensitiveTokenValue"
        with tempfile.TemporaryDirectory() as directory:
            cookies = Path(directory) / "fake.json"
            cookies.write_text(json.dumps([{"name":"ct0","value":value,"domain":".x.com"}]), encoding="utf-8")
            output = io.StringIO()
            with patch.object(scraper, "COOKIES_JSON", cookies), patch.object(scraper, "DEBUG", True), redirect_stdout(output):
                with scraper.build_session() as session:
                    self.assertEqual(value, session.headers["x-csrf-token"])
            self.assertNotIn(value[:8], output.getvalue())

    def test_image_referrer_omits_signed_paths_and_parameters(self):
        with patch.object(bookmark_images, "public_response", side_effect=bookmark_images.FetchError("retry", "mock")) as http:
            with self.assertRaises(bookmark_images.FetchError):
                bookmark_images.save_image("https://cdn.example/pic.png", Path("."), 1,
                                           "https://publisher.example/private/path?signature=secret#fragment",
                                           original_url=lambda url: url, allow_url=lambda url: True,
                                           asset_path=str, formats={}, timeout=1, maximum=5)
        self.assertEqual("https://publisher.example/", http.call_args.kwargs["headers"]["Referer"])
