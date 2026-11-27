"""Keep bookmark progress durable and retry work on previously saved posts."""
from collections import Counter
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import time

import bookmark_images
import bookmark_videos


@contextmanager
def atomic_text(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        encoding="utf-8", mode="w", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


@contextmanager
def archive_lock(progress_path):
    path = Path(progress_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise SystemExit(f"Another scraper has the archive open, or the lock is unavailable: {path}") from error
        yield
        # Closing the descriptor releases the lock, including after a crash.


def thread_note(entry):
    scan = entry.get("thread_scan") or {}
    status = scan.get("status", "unchecked")
    reason = (scan.get("reason") or "").replace("_", " ")
    result = f"{status} ({reason})" if reason else status
    return f"**Author thread check** — {result}.\n\n"


def coverage(entries):
    counts = {name: Counter() for name in ("Author threads", "X videos and GIFs", "YouTube videos", "Image references", "Linked page image checks")}
    for entry in entries:
        counts["Author threads"][(entry.get("thread_scan") or {}).get("status", "unchecked")] += 1
        for row in [entry, *entry.get("author_replies", [])]:
            if row.get("is_video"):
                status = bookmark_videos.native_status(row).split(":")[0]
                counts["X videos and GIFs"][status] += 1
        for article in entry.get("articles", []):
            if bookmark_videos.youtube_id(article.get("url", "")):
                status = bookmark_videos.public_article(article)["transcript_status"]
                counts["YouTube videos"][status] += 1
            if bookmark_images.page_kind(article.get("url", "")) == "article":
                counts["Linked page image checks"][article.get("image_scan_status") or "unchecked"] += 1
        assets = {a["url"] for a in entry.get("image_assets", [])}
        issues = entry.get("image_issues") or {}
        for src in bookmark_images.source_list(entry):
            url = src["url"]
            issue = issues.get(url, {})
            status = issue.get("status") or ("saved" if url in assets else "unchecked")
            counts["Image references"][status] += 1
    return counts


def coverage_text(entries):
    lines = []
    for name, status in coverage(entries).items():
        detail = ", ".join(f"{n} {key.replace('_', ' ')}" for key, n in sorted(status.items()))
        lines.append(f"- {name} — {detail or 'none recorded'}")
    return "\n".join(lines)


def repair_archive(api, limit):
    progress = api.load_progress()
    if not progress["entries"]:
        print("[repair] No saved bookmarks.")
        return
    session = query = None
    if any(api.thread_due(entry) for entry in progress["entries"]):
        try:
            session = api.build_session()
            query = api.find_tweetdetail_query_id(session)
        except (SystemExit, OSError) as exc:
            print(f"[repair] Thread session unavailable ({type(exc).__name__}).")
        if not query:
            print("[repair] Thread checks remain pending. Continuing other checks.")
    maintain(api, progress, session, query, limit=limit)
    print(coverage_text(progress["entries"]))


def maintain(api, progress, session, query, limit=None):
    """Rotate through saved records. Always checkpoint the full archive."""
    entries = progress["entries"]
    if not entries:
        return
    start = int(progress.get("repair_cursor") or 0) % len(entries)
    attempted = 0
    models = {}
    thread_retry_after = 0
    try:
        for offset in range(len(entries)):
            index = (start + offset) % len(entries)
            entry = entries[index]
            thread = bool(query and time.time() >= thread_retry_after and api.thread_due(entry))
            if not (thread or api.images_due(entry) or api.videos_due(entry)):
                continue
            attempted += 1
            if thread:
                scan = api.repair_thread(session, query, entry)
                if scan.get("reason") == "rate_limited":
                    thread_retry_after = scan["retry_after"]
                if scan.get("resume"):
                    api.save_progress(progress)
            if api.images_due(entry):
                api.repair_entry_images(entry)
            if api.videos_due(entry):
                api.repair_entry_videos(entry, models, checkpoint=lambda: api.save_progress(progress))
            progress["repair_cursor"] = (index + 1) % len(entries)
            if attempted % 5 == 0:
                api.save_progress(progress)
                print(f"[repair] Checked {attempted} bookmarks", flush=True)
            if limit and attempted >= limit:
                break
    finally:
        if attempted:
            api.save_progress(progress)
            api.write_markdown(entries)
    print(f"[repair] Checked {attempted} bookmarks with due work.")
    if thread_retry_after > time.time():
        print("[repair] X limited thread requests. Unfinished threads remain queued.")
