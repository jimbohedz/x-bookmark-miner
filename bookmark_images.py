"""Image discovery, safe downloads, and durable repair state."""

import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree

import requests


class FetchError(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def camo_source(url):
    parts = urlsplit(url)
    if parts.hostname == "camo.githubusercontent.com":
        try:
            original = bytes.fromhex(parts.path.rsplit("/", 1)[-1]).decode("utf-8")
            if urlsplit(original).scheme in ("https", "http"):
                return original
        except (UnicodeError, ValueError):
            pass
    return url


def decorative(url):
    original = urlsplit(camo_source(url))
    host = (original.hostname or "").lower()
    path = unquote(original.path).lower()
    return (host in {"img.shields.io", "shields.io", "badge.fury.io", "avatars.githubusercontent.com"}
            or (host == "abs.twimg.com" and "/emoji/" in path)
            or (host == "github.com" and path.endswith("/badge.svg"))
            or path.endswith(("/favicon.ico", "/favicon.png")))


def public_response(url, *, allow_url, timeout, headers):
    for _ in range(6):
        if not allow_url(url):
            raise FetchError("retry", "address_blocked_or_unresolved")
        try:
            response = requests.get(url, stream=True, timeout=timeout, headers=headers, allow_redirects=False)
        except requests.RequestException as exc:
            raise FetchError("retry", type(exc).__name__) from exc
        if response.is_redirect or response.is_permanent_redirect:
            target = response.headers.get("Location", "")
            response.close()
            if not target:
                raise FetchError("retry", "empty_redirect")
            url = urljoin(url, target)
            continue
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            status = response.status_code
            response.close()
            raise FetchError("unavailable" if status in {404, 410, 451} else "retry", f"http_{status}") from exc
        return response
    raise FetchError("retry", "too_many_redirects")


def limited_bytes(response, maximum):
    if int(response.headers.get("Content-Length") or 0) > maximum:
        raise FetchError("unsupported", "size_limit")
    data = bytearray()
    for chunk in response.iter_content(64 * 1024):
        if len(data) + len(chunk) > maximum:
            raise FetchError("unsupported", "size_limit")
        data.extend(chunk)
    if not data:
        raise FetchError("retry", "empty_response")
    return data


def is_svg(data):
    if b"<!ENTITY" in data or not bytes(data).lstrip().startswith(b"<"):
        return False
    try:
        return ElementTree.fromstring(data).tag in {"{http://www.w3.org/2000/svg}svg", "svg"}
    except (ElementTree.ParseError, ValueError):
        return False


def save_image(url, target_dir, index, referrer, *, original_url, allow_url, asset_path,
               formats, timeout, maximum):
    candidates = [original_url(url), url, camo_source(url)]
    parsed = urlsplit(url)
    path = parsed.path.split("/")
    if parsed.hostname == "github.com" and len(path) >= 6 and path[3] in {"blob", "raw"}:
        candidates.insert(0, "https://raw.githubusercontent.com/" + "/".join(path[1:3] + path[4:]))
    headers = {"User-Agent": "Mozilla/5.0"}
    if referrer:
        source = urlsplit(referrer)
        if source.scheme in {"http", "https"} and source.hostname and source.username is None:
            headers["Referer"] = source._replace(path="/", query="", fragment="").geturl()
    failures = []
    for candidate in dict.fromkeys(candidates):
        try:
            with public_response(candidate, allow_url=allow_url, timeout=timeout, headers=headers) as response:
                mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                data = limited_bytes(response, maximum)
                if mime == "image/svg+xml" and is_svg(data):
                    extension = "svg.txt"  # Preserve the bytes without opening active SVG as a document.
                else:
                    detected = next(((t, ext) for t, (ext, valid) in formats.items() if valid(data)), None)
                    if not detected or mime not in {detected[0], "", "application/octet-stream", "binary/octet-stream"}:
                        raise FetchError("unsupported", "invalid_image_or_format")
                    mime, extension = detected
                digest = hashlib.sha256(data).hexdigest()
                target_dir.mkdir(parents=True, exist_ok=True)
                path = target_dir / f"{index:02d}_{digest[:12]}.{extension}"
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                    temp = path.with_suffix(path.suffix + ".part")
                    try:
                        temp.write_bytes(data)
                        temp.replace(path)
                    finally:
                        temp.unlink(missing_ok=True)
                return {"url": url, "download_url": getattr(response, "url", candidate),
                        "local_path": asset_path(path), "sha256": digest, "bytes": len(data),
                        "content_type": mime}
        except FetchError as exc:
            failures.append(exc)
        except (requests.RequestException, ValueError) as exc:
            failures.append(FetchError("retry", type(exc).__name__))
    raise next((exc for exc in failures if exc.status == "retry"), failures[0])


def issue_state(status, reason, prior):
    attempts = int(prior.get("attempts", 0)) + 1
    record = {"status": status, "reason": reason, "attempts": attempts}
    if status == "retry":
        record["retry_at"] = int(time.time()) + min(7 * 86400, 3600 * 2 ** min(attempts - 1, 8))
    return record


def due(issue):
    return not issue or (issue.get("status") == "retry" and time.time() >= issue.get("retry_at", 0))


def source_list(entry):
    replies = {}
    for index, reply in enumerate(entry.get("author_replies", []), 1):
        for url in reply.get("image_urls", []):
            replies.setdefault(url, {"source": "author_thread", "reply_index": index,
                                      "referrer": reply.get("url") or entry.get("url", "")})
    sources = {}
    focal = set(entry.get("post_image_urls", []))
    for url in [*entry.get("image_urls", []), *entry.get("post_image_urls", [])]:
        sources[url] = (replies.get(url) if url not in focal else None) or {
            "source": "tweet", "referrer": entry.get("url", "")}
    for url, meta in replies.items():
        sources.setdefault(url, meta)
    for index, article in enumerate(entry.get("articles", []), 1):
        for url in article.get("image_urls", []):
            sources.setdefault(url, {"source": "article", "article_index": index,
                                     "article_url": article.get("url", ""), "referrer": article.get("url", "")})
    return [dict(url=url, **meta) for url, meta in sources.items() if url]


def attached_photo_urls(result):
    urls = []
    quoted = (result.get("quoted_status_result") or {}).get("result") or {}
    for tweet in (result, quoted):
        tweet = tweet.get("tweet") or tweet
        legacy = tweet.get("legacy") or {}
        media = (legacy.get("extended_entities") or legacy.get("entities") or {}).get("media", [])
        urls.extend(m.get("media_url_https") for m in media if m.get("type") == "photo")
        article = ((tweet.get("article") or {}).get("article_results") or {}).get("result") or {}
        for attachment in [article.get("cover_media") or {}, *(article.get("media_entities") or [])]:
            info = attachment.get("media_info") or {}
            if info.get("__typename") in {"ApiImage", None}:
                urls.append(info.get("original_img_url"))
    return list(dict.fromkeys(url for url in urls if url))


def valid_asset(asset, base, verify=False):
    try:
        path = base / asset["local_path"]
        if not asset.get("bytes") or not path.is_file() or path.stat().st_size != asset["bytes"]:
            return False
        if verify:
            with path.open("rb") as stream:
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            return digest.hexdigest() == asset.get("sha256")
        return True
    except (KeyError, OSError, TypeError):
        return False


def repair_files(entry, *, base, target, download, verify=False):
    assets = {asset["url"]: asset for asset in entry.get("image_assets", [])}
    issues = dict(entry.get("image_issues", {}))
    jobs = []
    for index, source in enumerate(source_list(entry), 1):
        url = source["url"]
        if url in assets and valid_asset(assets[url], base, verify):
            issues.pop(url, None)
            continue
        if url in assets:
            issues.pop(url, None)
            del assets[url]
        if source["source"] == "article" and decorative(url):
            issues[url] = {"status": "excluded", "reason": "page_decoration", "source": "article"}
        elif due(issues.get(url)):
            jobs.append((index, source))

    def fetch(job):
        index, source = job
        error = {}
        asset = download(source["url"], target, index, source["referrer"], failure=error)
        return source, asset, error

    saved = 0
    if jobs:
        with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
            for source, asset, error in pool.map(fetch, jobs):
                url = source["url"]
                if asset:
                    asset.update({k: v for k, v in source.items() if k not in {"url", "referrer"}})
                    assets[url] = asset
                    issues.pop(url, None)
                    saved += 1
                else:
                    issue = issue_state(error.get("status", "retry"), error.get("reason", "download_failed"), issues.get(url, {}))
                    issues[url] = dict(issue, source=source["source"])
    entry["image_assets"] = list(assets.values())
    entry["image_issues"] = issues
    return len(jobs), saved


def page_links(entry):
    urls = {url for a in entry.get("articles", []) for url in (a.get("url"), a.get("source_url"))}
    for item in [entry, *entry.get("author_replies", [])]:
        for url in item.get("expanded_urls", []):
            if isinstance(url, str) and url not in urls and urlsplit(url).scheme in {"http", "https"}:
                if page_kind(url) != "x_post":
                    urls.add(url)
                    yield url


def page_kind(url):
    p = urlsplit(url)
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("mobile.")
    if host in {"x.com", "twitter.com"} and not p.path.startswith(("/i/article/", "/i/articles/")):
        return "x_post"
    if host in {"youtube.com", "m.youtube.com", "youtu.be"}:
        return "video_page"
    return "article"


def scan_state(url, content, images):
    kind = page_kind(url)
    if kind != "article":
        return kind
    if isinstance(content, str) and len(content) < 1200 and re.search(
        r"^(?:just a moment\b|checking your browser\b|verify (?:that )?you are human\b|access denied\b)",
        content.lstrip(), re.I
    ):
        return "retry"
    return "checked" if content or images else "retry"


def article_due(article):
    status = article.get("image_scan_status")
    if status == "retry":
        return time.time() >= article.get("image_scan_retry_at", 0)
    return not status


def scan_fields(url, content, images, failure=None, attempts=0):
    status = scan_state(url, content, images)
    result = {"image_scan_status": status, "image_scan_complete": status == "checked"}
    if status == "retry":
        failure = failure or {}
        issue = issue_state(failure.get("status", "retry"), failure.get("reason", "empty_or_unavailable_page"),
                            {"attempts": attempts})
        result.update(image_scan_status=issue["status"], image_scan_reason=issue["reason"],
                      image_scan_retry_at=issue.get("retry_at", 0), image_scan_attempts=issue["attempts"])
    return result


def repair_article(article, fetch):
    url = article.get("url", "")
    legacy = scan_state(url, article.get("content"), article.get("image_urls"))
    if (page_kind(url) != "article" or
            (not article.get("image_scan_status") and article.get("image_scan_complete") and legacy == "checked")):
        article.update(image_scan_status=legacy, image_scan_complete=legacy == "checked")
        return 0
    original = list(article.get("image_urls", []))
    failure = {}
    real, content, images = fetch(url, failure=failure)
    if real != url:
        article.setdefault("source_url", url)
    if content and scan_state(real, content, images) == "checked" and (not article.get("content") or legacy == "retry"):
        article["content"] = content
    for field in ("image_scan_reason", "image_scan_retry_at"):
        article.pop(field, None)
    article.update(url=real, image_urls=list(dict.fromkeys(original + images)),
                   **scan_fields(real, content, images, failure, article.get("image_scan_attempts", 0)))
    return 1
