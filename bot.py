import html
import json
import logging
import os
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import feedparser
import requests

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_IDS = [c.strip() for c in os.environ["CHAT_ID"].split(",") if c.strip()]
# CHAT_ID can hold one or more IDs separated by commas: @channel1,-1001234567890
FEED_URLS = [u.strip() for u in re.split(r"[,\n]", os.environ["FEED_URL"]) if u.strip()]
# FEED_URL can hold one or more feed links, separated by commas or new lines
SHOW_LINK = os.getenv("SHOW_LINK", "1") == "1"  # add a link to the full story
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "600"))  # seconds
SEEN_FILE = os.getenv("SEEN_FILE", "seen.json")
SUMMARY_LIMIT = int(os.getenv("SUMMARY_LIMIT", "600"))  # characters

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")


def load_seen():
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f)


def entry_id(entry):
    return entry.get("id") or entry.get("link") or entry.get("title")


def clean_text(raw):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def truncate(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(".,;:!?") + "…"


def get_summary(entry):
    raw = entry.get("summary")
    if not raw and entry.get("content"):
        raw = entry["content"][0].get("value", "")
    return truncate(clean_text(raw), SUMMARY_LIMIT)


BAD_IMAGE_HINTS = ("logo", "avatar", "emoji", "spinner", "placeholder", "blank.", "pixel", "1x1")
IMG_ATTRS = ("data-src", "data-lazy-src", "data-original", "src")  # lazy-load attributes first


def good_image_url(url, base=""):
    if not url or url.strip().startswith("data:"):
        return None
    url = urljoin(base, html.unescape(url.strip()))
    if not url.startswith("http"):
        return None
    if any(hint in url.lower() for hint in BAD_IMAGE_HINTS):
        return None
    return url


def images_in_html(html_text, base=""):
    urls = []
    for tag in re.findall(r"<img\b[^>]*>", html_text or "", re.I):
        for attr in IMG_ATTRS:
            match = re.search(rf'(?<![\w-]){attr}=["\']([^"\']+)["\']', tag, re.I)
            if match:
                url = good_image_url(match.group(1), base)
                if url:
                    urls.append(url)
                    break
    return urls


def get_og_image(page_url):
    """Fetch the article page and read its preview image (og:image)."""
    if not page_url:
        return None
    try:
        r = requests.get(page_url, headers={"User-Agent": USER_AGENT}, timeout=20)
    except requests.RequestException as exc:
        logging.warning("Could not open article page: %s", exc)
        return None
    if not r.ok:
        logging.warning("Article page returned HTTP %s", r.status_code)
        return None
    head = r.text[:300000]
    patterns = (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, head, re.I)
        if match:
            return html.unescape(match.group(1))
    return None


def get_wp_featured_image(entry):
    """WordPress sites: ask the site's REST API for the post's featured image."""
    link = entry.get("link", "")
    parsed = urlparse(link)
    if not parsed.scheme or not parsed.netloc:
        return None
    base = f"{parsed.scheme}://{parsed.netloc}"
    post_id = re.search(r"[?&]p=(\d+)", entry.get("id", "") or "")
    if post_id:
        api, params = f"{base}/wp-json/wp/v2/posts/{post_id.group(1)}", {}
    else:
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            return None
        api, params = f"{base}/wp-json/wp/v2/posts", {"slug": parts[-1]}
    params["_embed"] = "wp:featuredmedia"
    try:
        r = requests.get(api, params=params, headers={"User-Agent": USER_AGENT}, timeout=20)
        if not r.ok:
            logging.info("WordPress API returned HTTP %s", r.status_code)
            return None
        data = r.json()
    except (requests.RequestException, ValueError) as exc:
        logging.info("WordPress API not usable: %s", exc)
        return None
    if isinstance(data, list):
        data = data[0] if data else {}
    media = ((data.get("_embedded") or {}).get("wp:featuredmedia") or [{}])[0]
    sizes = (media.get("media_details") or {}).get("sizes") or {}
    for key in ("large", "medium_large", "full"):
        url = (sizes.get(key) or {}).get("source_url")
        if url:
            return url
    return media.get("source_url")


def get_image(entry):
    """Return (image_url, where_it_came_from), or (None, None)."""
    base = entry.get("link", "")
    urls = []
    for m in entry.get("media_content", []):
        url = m.get("url", "")
        if (
            m.get("medium") == "image"
            or m.get("type", "").startswith("image")
            or url.lower().split("?")[0].endswith(IMAGE_EXTS)
        ):
            urls.append(url)
    for m in entry.get("media_thumbnail", []):
        urls.append(m.get("url", ""))
    for link in entry.get("links", []):
        if link.get("rel") == "enclosure" and link.get("type", "").startswith("image"):
            urls.append(link.get("href", ""))
    for url in urls:
        url = good_image_url(url, base)
        if url:
            return url, "feed media tag"

    parts = [entry.get("summary", "")]
    if entry.get("content"):
        parts.append(entry["content"][0].get("value", ""))
    for part in parts:
        found = images_in_html(part, base)
        if found:
            return found[0], "picture inside the feed item"

    og = get_og_image(base)
    if og:
        return urljoin(base, og), "article preview image (og:image)"

    wp = get_wp_featured_image(entry)
    if wp:
        return urljoin(base, wp), "WordPress featured image"
    return None, None


def telegram(method, payload):
    for _ in range(3):
        r = requests.post(f"{API_BASE}/{method}", json=payload, timeout=30)
        if r.status_code == 429:  # rate limited
            wait = r.json().get("parameters", {}).get("retry_after", 5)
            time.sleep(wait + 1)
            continue
        if not r.ok:
            logging.error("Telegram %s error: %s", method, r.text)
            return False
        return True
    return False


def send_to(chat_id, entry, image):
    title = html.escape(truncate(clean_text(entry.get("title", "New post")), 200))
    summary = html.escape(get_summary(entry))
    text = f"<b>{title}</b>"
    if summary:
        text += f"\n\n{summary}"
    link = entry.get("link", "")
    if SHOW_LINK and link:
        text += f'\n\n<a href="{html.escape(link, quote=True)}">Read the full story</a>'

    if image:
        ok = telegram(
            "sendPhoto",
            {
                "chat_id": chat_id,
                "photo": image,
                "caption": text,
                "parse_mode": "HTML",
            },
        )
        if ok:
            return True
        logging.info("Photo failed, sending text only")

    return telegram(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            # no picture found: let Telegram show its own preview card of the link
            "disable_web_page_preview": not (SHOW_LINK and link),
        },
    )


def send(entry):
    # Post to every channel; count as sent if at least one succeeded
    image, source = get_image(entry)
    logging.info("Image: %s", f"{image} (from {source})" if image else "none found")
    results = []
    for chat_id in CHAT_IDS:
        ok = send_to(chat_id, entry, image)
        if not ok:
            logging.warning("Failed to post to %s", chat_id)
        results.append(ok)
        time.sleep(1)
    return any(results)


def parse_feed(content):
    # sanitize_html=False keeps lazy-load attributes such as data-src, which
    # feedparser would otherwise strip. We only read text and picture links.
    return feedparser.parse(content, sanitize_html=False)


def check_feed(url, seen):
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    logging.info("Feed %s: HTTP %s, %d bytes", url, resp.status_code, len(resp.content))
    resp.raise_for_status()
    feed = parse_feed(resp.content)
    entries = [e for e in feed.entries if entry_id(e)]
    logging.info("Feed returned %d entries (%s)", len(entries), feed.get("version") or "unknown type")
    if not entries:
        logging.warning("No entries found in %s, nothing to do", url)
        return seen

    # Each feed gets a marker once it has been set up. A brand-new feed is
    # recorded silently so adding it never floods your channels.
    marker = f"feed:{url}"
    ids = {entry_id(e) for e in entries}
    if marker not in seen:
        seen.add(marker)
        if not (ids & seen):
            seen |= ids
            save_seen(seen)
            logging.info("New feed: marked %d existing items as seen", len(ids))
            return seen
        save_seen(seen)  # feed was already in use before markers existed

    new_entries = [e for e in entries if entry_id(e) not in seen]
    for entry in reversed(new_entries):  # oldest first
        if send(entry):
            seen.add(entry_id(entry))
            save_seen(seen)
            logging.info("Posted: %s", entry.get("title"))
        time.sleep(3)  # stay under Telegram's rate limits
    return seen


def check_feeds(seen):
    failures = 0
    for url in FEED_URLS:
        try:
            seen = check_feed(url, seen)
        except Exception:
            failures += 1
            logging.exception("Error with feed %s", url)
    return seen, failures


def main():
    seen = load_seen()
    if os.getenv("RUN_ONCE") == "1":  # for GitHub Actions: check once and exit
        seen, failures = check_feeds(seen)
        if failures:
            sys.exit(1)  # make the run show red so you notice a broken feed
        return
    while True:
        seen, _ = check_feeds(seen)
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
