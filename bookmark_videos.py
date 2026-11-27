"""Repair native video and YouTube transcripts without changing bookmark membership."""

import html
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def youtube_id(url):
    if not isinstance(url, str) or not url:
        return ""
    try:
        parsed = urlsplit(url if "://" in url else "https://" + url)
        if parsed.scheme not in {"http", "https"}:
            return ""
        host = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    parts = parsed.path.strip("/").split("/")
    if host in {"youtu.be", "www.youtu.be"}:
        key = parts[0]
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
                  "youtube-nocookie.com", "www.youtube-nocookie.com"}:
        if parts == ["watch"]:
            key = parse_qs(parsed.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in {"shorts", "embed", "live", "v"}:
            key = parts[1]
        else:
            return ""
    else:
        return ""
    return key if re.fullmatch(r"[\w-]{11}", key, re.ASCII) else ""


def _caption_error(exc):
    # The library wraps HTTP errors and leaves the response on the original error.
    for error in (exc, exc.__cause__, exc.__context__):
        code = getattr(getattr(error, "response", None), "status_code", None)
        if code == 429:
            return "rate_limited"
        if code in {401, 403, 407, 451}:
            return "access_denied"
    return {
        "VideoUnplayable": "video_unplayable", "VideoUnavailable": "video_unavailable",
        "TranscriptsDisabled": "captions_disabled", "NoTranscriptFound": "no_captions",
        "RequestBlocked": "request_blocked", "IpBlocked": "request_blocked",
        "TooManyRequests": "rate_limited", "AgeRestricted": "access_denied",
        "PoTokenRequired": "access_denied", "FailedToCreateConsentCookie": "access_denied",
    }.get(type(exc).__name__, "caption_fetch_failed")


def read_captions(key, api_type=None):
    try:
        if api_type is None:
            from youtube_transcript_api import YouTubeTranscriptApi as api_type
        if hasattr(api_type, "list"):
            tracks = list(api_type().list(key))
        else:
            tracks = list(api_type.list_transcripts(key))
        # Prefer English captions, then use the video's available language.
        tracks.sort(key=lambda t: (t.language_code.split("-")[0] != "en", t.is_generated))
        status = "no_captions"
        for track in tracks:
            try:
                rows = track.fetch()
                text = " ".join(html.unescape(
                    r["text"] if isinstance(r, dict) else r.text
                ).strip() for r in rows).strip()
            except Exception as exc:
                reason = _caption_error(exc)
                if reason not in {"caption_fetch_failed", "no_captions"}:
                    return {"transcript_status": reason}
                if reason == "caption_fetch_failed":
                    status = reason
                continue
            if text:
                kind = "automatic" if track.is_generated else "manual"
                return {"transcript_text": text, "transcript_status": "ok",
                        "transcript_source": f"youtube:{kind}:{track.language_code}"}
    except ImportError:
        status = "caption_api_missing"
    except Exception as exc:
        status = _caption_error(exc)
    return {"transcript_status": status}


def fetch_captions(key, timeout=60):
    # Older transcript API versions have no request timeout.
    try:
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), key],
                              capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        if proc.returncode == 0:
            return json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        return {"transcript_status": "caption_timeout"}
    except (OSError, ValueError):
        pass
    return {"transcript_status": "caption_fetch_failed"}


def caption_text(article):
    if article.get("transcript_status") == "ok" and article.get("transcript_source"):
        return (article.get("transcript_text") or "").strip()
    return ""


def public_article(article):
    if not youtube_id(article.get("url", "")):
        return dict(article)
    result = dict(article)
    result.pop("legacy_unverified_content", None)
    result["content"] = caption_text(article)
    result.setdefault("transcript_status", "unchecked")
    if result["transcript_status"] == "ok" and not result["content"]:
        result["transcript_status"] = "missing_text"
    return result


def partial(row):
    return (row.get("video_transcript") or "").rstrip().endswith("[truncated at 50K chars]")


def native_status(row):
    if partial(row):
        return "partial"
    if (row.get("video_transcript") or "").strip():
        return "ok"
    status = row.get("video_transcript_status") or "unchecked"
    return "missing_text" if status == "ok" else status


def _recent(timestamp):
    try:
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00")) > (
            datetime.now(timezone.utc) - timedelta(days=7))
    except (ValueError, TypeError, AttributeError):
        return False


def _linked_ids(entry):
    found = set()
    for row in [entry, *entry.get("author_replies", [])]:
        urls = list(row.get("expanded_urls") or [])
        text = (row.get("full_text") or row.get("text") or row.get("summary") or "").split("\n\n--- ", 1)[0]
        urls.extend(re.findall(r"https?://[^\s<>\]\)]+", text))
        for url in urls:
            if isinstance(url, str):
                key = youtube_id(html.unescape(url.rstrip(".,;!?")))
                if key and key not in found:
                    found.add(key)
                    yield key


def targets(entry, retry=False, max_seconds=0):
    for row in [entry, *entry.get("author_replies", [])]:
        if not row.get("is_video"):
            continue
        status = native_status(row)
        if status in {"ok", "silent_animation", "confirmed_no_audio"}:
            continue
        if row.get("video_media_type") != "animated_gif":
            attempt = row.get("video_transcript_status") or ""
            if attempt.startswith("duration_too_long:") and max_seconds:
                duration = re.search(r":(\d+)", attempt)
                if duration and int(duration[1]) > max_seconds:
                    continue
            if (not attempt.startswith("duration_too_long:") and row.get("video_check_version") == 2
                    and not retry and _recent(row.get("video_transcript_checked_at"))):
                continue
        yield "native", row, ""
    known = set()
    for article in entry.get("articles", []):
        key = youtube_id(article.get("url", ""))
        if not key:
            continue
        known.add(key)
        if not caption_text(article) and (retry or not _recent(article.get("transcript_checked_at"))):
            yield "youtube", article, key
    for key in _linked_ids(entry):
        if key not in known:
            yield "new_youtube", None, key


def repair(entry, models, transcribe, retry=False, max_seconds=0, limit=0, checkpoint=None):
    attempted = complete = 0
    for kind, row, key in targets(entry, retry, max_seconds):
        now = datetime.now(timezone.utc).isoformat()
        if kind == "native":
            if row.get("video_media_type") == "animated_gif":
                text, status = "", "silent_animation"
            elif row.get("url"):
                text, models["whisper"], status = transcribe(row["url"], models.get("whisper"))
            else:
                text, status = "", "missing_url"
            if text:
                row["video_transcript"] = text
                complete += 1
                if row is entry and "\n\n--- VIDEO TRANSCRIPT ---\n\n" in (row.get("full_text") or ""):
                    row["full_text"] = row["full_text"].split("\n\n--- VIDEO TRANSCRIPT ---\n\n", 1)[0] + "\n\n--- VIDEO TRANSCRIPT ---\n\n" + text
            row.update(video_transcript_status=status, video_transcript_checked_at=now, video_check_version=2)
        else:
            if row is None:
                row = {"url": "https://www.youtube.com/watch?v=" + key, "content": ""}
                entry.setdefault("articles", []).append(row)
            cache = models.setdefault("youtube", {})
            if key not in cache:
                result = fetch_captions(key)
                status = result["transcript_status"]
                if status in {"no_captions", "captions_disabled"}:
                    url = "https://www.youtube.com/watch?v=" + key
                    text, models["whisper"], audio_status = transcribe(url, models.get("whisper"))
                    result["caption_status"] = status
                    result["transcript_status"] = audio_status
                    if text:
                        result.update(transcript_text=text, transcript_status="ok",
                                      transcript_source="whisper:public_youtube_audio")
                cache[key] = result
            result = cache[key]
            if row.get("content") and not caption_text(row):
                row.setdefault("legacy_unverified_content", row["content"])
            row.update(result, youtube_id=key, transcript_checked_at=now)
            row["content"] = caption_text(row)
            complete += bool(row["content"])
        attempted += 1
        if checkpoint:
            checkpoint()
        if limit and attempted >= limit:
            break
    return attempted, complete


if __name__ == "__main__":
    print(json.dumps(read_captions(sys.argv[1])))
