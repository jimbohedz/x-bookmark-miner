"""Collect the portion of a bookmark's conversation that X makes visible."""
from datetime import datetime, timezone
import json
import time
from urllib.parse import urlsplit

import requests


class XSession(requests.Session):
    """Keep X credentials on X, including when an endpoint redirects."""
    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        host = url.hostname or ""
        if url.scheme != "https" or not (host in {"x.com", "twitter.com"} or host.endswith((".x.com", ".twitter.com"))):
            raise requests.exceptions.InvalidURL("The authenticated X session cannot contact this destination.")
        return super().send(request, **kwargs)


def thread_due(entry, now=None):
    scan = entry.get("thread_scan", {})
    now = time.time() if now is None else now
    return now >= scan.get("retry_after", 0)


def _timeline_items(instructions):
    """TweetDetail can append entries, replace a cursor, or extend an existing module."""
    for instruction in instructions:
        entries = list(instruction.get("entries", []))
        if instruction.get("entry"):
            entries.append(instruction["entry"])
        modules = list(instruction.get("moduleItems", []))
        for entry in entries:
            if entry.get("entryId", "").lower().startswith("tweetdetailrelatedtweets"):
                continue
            content = entry.get("content", {})
            if not content.get("promotedMetadata"):
                yield entry.get("entryId", ""), content.get("itemContent", content)
                modules.extend(content.get("items", []))
        for module in modules:
            item = module.get("item", {}).get("itemContent", {})
            yield module.get("entryId", ""), item


def _user_id(result):
    user = result.get("core", {}).get("user_results", {}).get("result", {})
    return str(result.get("legacy", {}).get("user_id_str") or user.get("rest_id") or "")


def _author_nodes(entry, work):
    """Use reply ancestry for a bookmarked subthread; keep author answers to readers."""
    focal = str(entry["id"])
    parents = work["parents"]
    candidates = work["candidates"]
    anchors = {focal}
    seen = set()
    current = focal
    while current and current not in seen:
        seen.add(current)
        if current in candidates:
            anchors.add(current)
        current = parents.get(current)
    root = work.get("conversation")
    root_by_author = root in anchors
    work.pop("unlinked_reply", None)
    replies = []
    for identifier, row in candidates.items():
        if identifier == focal:
            continue
        if root_by_author and root and row.get("conversation_id") == root:
            replies.append(row)
            continue
        current = identifier
        seen = set()
        while current and current not in seen:
            if current in anchors:
                replies.append(row)
                break
            seen.add(current)
            current = parents.get(current)
        if current and current not in parents and root and row.get("conversation_id") == root:
            work["unlinked_reply"] = True
    return replies


def _refresh_search_text(entry):
    """Keep the existing search field in sync, including records with an old cached thread."""
    text = entry.get("full_text", entry.get("summary"))
    if text is None:
        return  # A newly fetched timeline item assembles this field after collection.
    thread_marker = "\n\n--- THREAD ---\n\n"
    video_marker = "\n\n--- VIDEO TRANSCRIPT ---\n\n"
    replies = entry.get("author_replies", [])
    if not replies and thread_marker not in text:
        return
    post = text.split(thread_marker, 1)[0].split(video_marker, 1)[0]
    if replies:
        parts = [f"[{i}/{len(replies)}] {reply.get('text', '')}" for i, reply in enumerate(replies, 1)]
        post += thread_marker + "\n\n".join(parts)
    transcript = entry.get("video_transcript") or text.partition(video_marker)[2].split(thread_marker, 1)[0]
    if transcript:
        post += video_marker + transcript
    if post != text:
        entry["full_text"] = post


def scan_thread(session, query_id, entry, features, parse_tweet, max_pages=4):
    focal = str(entry.get("id") or "")
    old_scan = entry.get("thread_scan", {})
    old_replies = entry.get("author_replies", [])
    work = old_scan.get("resume") or {
        "pending": [[focal, ""]], "visited": [], "parents": {}, "candidates": {},
    }
    pending = work["pending"]
    reason = ""
    retry_after = 0
    status = "partial"
    rate_reset = vars(session).get("_bookmark_thread_retry_after", 0) if session is not None else 0

    if not focal or not query_id or session is None:
        reason = "missing_query_or_post"
    elif time.time() < rate_reset:
        reason, retry_after = "rate_limited", rate_reset

    for _ in range(max_pages):
        if reason or not pending:
            break
        anchor, cursor = pending[0]
        variables = {
            "focalTweetId": anchor, "with_rux_injections": False,
            "includePromotedContent": False, "withCommunity": True,
            "withQuickPromoteEligibilityTweetFields": False,
            "withBirdwatchNotes": False, "withVoice": True, "withV2Timeline": True,
        }
        if cursor:
            variables["cursor"] = cursor
        try:
            response = session.get(
                f"https://x.com/i/api/graphql/{query_id}/TweetDetail",
                params={"variables": json.dumps(variables), "features": json.dumps(features)},
                timeout=15,
            )
            if response.status_code == 429:
                now = int(time.time())
                headers = response.headers
                reset = str(headers.get("x-rate-limit-reset", ""))
                delay = str(headers.get("retry-after", ""))
                retry_after = max(now + 1, int(reset) if reset.isdigit() else now + (
                    int(delay) if delay.isdigit() else 900))
                session._bookmark_thread_retry_after = retry_after
                reason = "rate_limited"
                break
            if response.status_code != 200:
                reason = f"http_{response.status_code}"
                if cursor and response.status_code == 400:
                    work = {}
                break
            payload = response.json()
        except (requests.RequestException, ValueError, OSError) as exc:
            reason = type(exc).__name__
            break

        timeline = (payload.get("data") or {}).get("threaded_conversation_with_injections_v2") or {}
        instructions = timeline.get("instructions")
        if not isinstance(instructions, list) or (payload.get("errors") and not instructions):
            reason = "timeline_missing"
            break
        records = {}
        cursors = []
        tombstone = False
        unknown_cursor = False
        for item_id, item in _timeline_items(instructions):
            if item.get("promotedMetadata"):
                continue
            kind = (item.get("cursorType") or "").lower()
            if kind and item.get("value"):
                if kind in {"bottom", "showmore", "showmorethreads", "showmorethreadsprompt", "gap"}:
                    cursors.append(item["value"])
                elif kind != "top":
                    unknown_cursor = True
            raw = (item.get("tweet_results") or {}).get("result") or {}
            if raw.get("__typename") == "TweetWithVisibilityResults":
                raw = raw.get("tweet") or {}
            if item_id == f"tweet-{anchor}" and (
                raw.get("__typename") in {"TweetTombstone", "TweetUnavailable"}
                or item.get("itemType") == "TimelineTweetTombstone"
            ):
                tombstone = True
            if not raw.get("rest_id") or not raw.get("legacy"):
                continue
            identifier = str(raw["rest_id"])
            records[identifier] = raw
            work["parents"][identifier] = str(raw["legacy"].get("in_reply_to_status_id_str") or "")
        if not cursor and anchor not in records:
            reason = "post_unavailable" if tombstone else "focal_post_missing"
            if anchor == focal and tombstone:
                status = "unavailable"
            break

        if focal in records:
            source = records[focal]
            work["user"] = _user_id(source) or work.get("user", "")
            work["conversation"] = str(source["legacy"].get("conversation_id_str") or work.get("conversation", ""))
            parsed = parse_tweet(source)
            if parsed:
                work["author"] = parsed["author"].casefold()
                links = [link["expanded_url"] for link in source["legacy"].get("entities", {}).get("urls", [])
                         if link.get("expanded_url")]
                entry["expanded_urls"] = list(dict.fromkeys([*entry.get("expanded_urls", []), *links]))
                entry["post_image_urls"] = list(dict.fromkeys(
                    [*entry.get("post_image_urls", []), *parsed.get("image_urls", [])]))
                entry["image_urls"] = list(dict.fromkeys(
                    [*entry.get("image_urls", []), *entry["post_image_urls"]]))
                entry["is_video"] = bool(entry.get("is_video") or parsed.get("is_video"))
                if parsed.get("video_media_type"):
                    entry["video_media_type"] = parsed["video_media_type"]
        author = work.get("author") or str(entry.get("author", "")).casefold()
        more_anchors = []
        for identifier, raw in records.items():
            parsed = parse_tweet(raw)
            if not parsed:
                continue
            user_id = _user_id(raw)
            if work.get("user") and user_id:
                same_author = work["user"] == user_id
            else:
                same_author = author not in {"", "unknown"} and parsed["author"].casefold() == author
            if not same_author:
                continue
            legacy = raw["legacy"]
            parent = work["parents"][identifier]
            conversation = str(legacy.get("conversation_id_str") or "")
            work["candidates"][identifier] = {
                "id": identifier, "url": parsed["url"], "text": parsed["text"].strip(),
                "parent_id": parent, "conversation_id": conversation,
                "is_video": bool(parsed.get("is_video")), "image_urls": parsed.get("image_urls", []),
                "expanded_urls": [link["expanded_url"] for link in legacy.get("entities", {}).get("urls", [])
                                  if link.get("expanded_url")],
            }
            if parsed.get("video_media_type"):
                work["candidates"][identifier]["video_media_type"] = parsed["video_media_type"]
            if identifier == anchor and not cursor and parent and parent not in work["parents"]:
                more_anchors.append(parent)
        # A mid-thread bookmark may not expose sibling branches which are visible from its root.
        root = work.get("conversation")
        if anchor == focal and not cursor and root and root != focal and (
            root in work["candidates"] or root not in work["parents"]
        ):
            more_anchors.append(root)

        pending.pop(0)
        work["visited"].append([anchor, cursor])
        if not cursor and anchor in records:
            count = records[anchor]["legacy"].get("reply_count")
            if isinstance(count, int):
                work.setdefault("reported_counts", {})[anchor] = count
        for new_anchor in more_anchors:
            request = [new_anchor, ""]
            if request not in pending and request not in work["visited"]:
                pending.append(request)
        # A continuation containing only a bottom cursor is X's normal empty final page.
        no_replies = anchor in records and records[anchor]["legacy"].get("reply_count") == 0
        if records and not no_replies and (anchor == focal or anchor in work["candidates"]):
            for value in dict.fromkeys(cursors):
                request = [anchor, value]
                if request in work["visited"]:
                    work["incomplete_reason"] = "repeated_cursor"
                elif request not in pending:
                    pending.append(request)
        if unknown_cursor:
            work["incomplete_reason"] = "unsupported_cursor"

    if work:
        replies = _author_nodes(entry, work)
        previous = {str(r["id"]): r for r in entry.get("author_replies", []) if r.get("id")}
        previous.update({str(r["id"]): r for r in entry.get("thread_previously_saved", []) if r.get("id") and str(r["id"]) not in previous})
        current = {}
        for row in replies:
            old = previous.pop(row["id"], {})
            current[row["id"]] = {**old, **row, "image_urls": list(dict.fromkeys(
                [*old.get("image_urls", []), *row["image_urls"]]))}
        if not pending and not reason:
            reason = work.get("incomplete_reason", "")
            if work.get("unlinked_reply"):
                reason = reason or "unverified_parent_path"
            for anchor, count in work.get("reported_counts", {}).items():
                visible = sum(parent == anchor for parent in work["parents"].values())
                if visible < count:
                    reason = reason or "additional_replies_not_visible"
            if not reason:
                status = "complete"
                if previous:
                    entry["thread_previously_saved"] = list(previous.values())
                else:
                    entry.pop("thread_previously_saved", None)
        if status != "complete":
            current.update({str(r["id"]): r for r in entry.get("author_replies", [])
                            if r.get("id") and str(r["id"]) not in current})
        entry["author_replies"] = sorted(current.values(), key=lambda r: (len(str(r["id"])), str(r["id"])))
        _refresh_search_text(entry)
    now = int(time.time())
    scan = {"status": status, "reason": reason or ("page_budget" if pending else ""),
            "checked_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")}
    if not retry_after:
        # Recheck completed threads for later follow-ups. Back off temporarily on errors.
        delay = 86400 if status == "complete" else 0 if scan["reason"] == "page_budget" else 900
        if reason == "additional_replies_not_visible":
            unchanged = old_scan.get("reason") == reason and old_replies == entry.get("author_replies", [])
            delay = (7 if unchanged else 1) * 86400
        if status == "unavailable":
            delay = 7 * 86400
        retry_after = now + delay
    scan["retry_after"] = retry_after
    if status == "partial" and work and pending:
        scan["resume"] = work
    entry["thread_scan"] = scan
    return scan
