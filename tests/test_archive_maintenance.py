import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import bookmark_archive as archive


class ArchiveMaintenanceTests(unittest.TestCase):
    def test_interrupted_write_keeps_prior_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "progress.json"
            path.write_text("original", encoding="utf-8")
            with self.assertRaises(KeyboardInterrupt):
                with archive.atomic_text(path) as out:
                    out.write("incomplete")
                    raise KeyboardInterrupt
            self.assertEqual("original", path.read_text(encoding="utf-8"))
            self.assertEqual([path], list(path.parent.iterdir()))

    def test_only_one_writer_and_release_after_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "progress.json"
            with archive.archive_lock(path):
                with self.assertRaises(SystemExit):
                    with archive.archive_lock(path):
                        self.fail("A second writer acquired the same archive")
            with archive.archive_lock(path):
                pass

    def test_rotation_and_checkpoint_keep_full_archive(self):
        entries = [{"id": str(n)} for n in range(4)]
        state = {"entries": entries}
        seen = []
        def record(entry, models, checkpoint):
            seen.append(entry["id"])
            checkpoint()
        api = SimpleNamespace(thread_due=lambda e: False, images_due=lambda e: False, videos_due=lambda e: True,
                              repair_entry_videos=record, save_progress=Mock(), write_markdown=Mock())
        for _ in range(2):
            archive.maintain(api, state, None, None, limit=2)
        self.assertEqual(["0","1","2","3"], seen)
        self.assertEqual(0, state["repair_cursor"])
        self.assertTrue(all(call.args[0] is state for call in api.save_progress.call_args_list))

    def test_rate_limit_keeps_independent_media_work_running(self):
        entries = [{"id": str(n)} for n in range(2)]
        api = SimpleNamespace(thread_due=lambda e: True, images_due=lambda e: True, videos_due=lambda e: False,
                              repair_thread=Mock(return_value={"reason":"rate_limited", "retry_after": 10**12}),
                              repair_entry_images=Mock(), save_progress=Mock(), write_markdown=Mock())
        archive.maintain(api, {"entries":entries}, object(), "query")
        self.assertEqual(1, api.repair_thread.call_count)
        self.assertEqual(2, api.repair_entry_images.call_count)

    def test_coverage_keeps_unverified_media_visible(self):
        entries = [{"id":"demo", "image_urls":["https://example.org/missing.png"], "is_video":True,
                    "articles":[{"url":"https://youtu.be/12345678901", "content":"Footer"}]}]
        counts = archive.coverage(entries)
        for lane in ("Author threads", "Image references", "X videos and GIFs", "YouTube videos"):
            self.assertEqual(1, counts[lane]["unchecked"])
