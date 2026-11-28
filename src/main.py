import asyncio
import html
import re
from typing import Any
from urllib.parse import quote
import httpx
from apify import Actor

SEARCH_URL_TEMPLATE = "https://chromewebstore.google.com/search/{query}?hl=en"
DETAIL_URL_TEMPLATE = "https://chromewebstore.google.com/detail/{ext_id}?hl=en"

IGNORED_EMAIL_DOMAINS = (
    "google.com",
    "gstatic.com",
    "googleusercontent.com",
    "example.com",
    "w3.org",
    "schema.org",
    "sentry.io",
    "chromium.org",
)


def extract_id_from_entry(raw_value: str) -> str:
    text = raw_value.strip()
    if not text:
        return ""
    match = re.search(r"\b([a-p]{32})\b", text)
    return match.group(1) if match else ""


def extract_ids_from_search_html(html_text: str) -> list[str]:
    patterns = [
        r"(?:\\?/)detail(?:\\?/)[^/\\\"'\s?&#]+(?:\\?/)([a-p]{32})",
        r'data-item-id="([a-p]{32})"',
        r'\[\s*"([a-p]{32})"\s*,\s*"https://lh3\.googleusercontent\.com',
    ]
    found: list[str] = []
    seen: set[str] = set()
    for pattern in patterns:
        for ext_id in re.findall(pattern, html_text):
            if ext_id not in seen:
                seen.add(ext_id)
                found.append(ext_id)
    return found


def parse_short_number(raw_text: str) -> int:
    text = raw_text.strip().upper().replace(",", "").replace("+", "")
    if not text:
        return 0
    multiplier = 1
    if text.endswith("K"):
        multiplier = 1000
        text = text[:-1]
    elif text.endswith("M"):
        multiplier = 1000000
        text = text[:-1]
    elif text.endswith("B"):
        multiplier = 1000000000
        text = text[:-1]
    try:
        return int(float(text) * multiplier)
    except ValueError:
        return 0


def extract_meta_content(html_text: str, key: str) -> str:
    patterns = [
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(key)}["\'][^>]+content=["\']([^"\']*)["\']',
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+(?:property|name)=["\']{re.escape(key)}["\']',
    ]
    for pat in patterns:
        m = re.search(pat, html_text, re.IGNORECASE)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def strip_to_plain_text(html_text: str) -> str:
    no_script = re.sub(r"<script[^>]*>.*?</script>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
    no_style = re.sub(r"<style[^>]*>.*?</style>", " ", no_script, flags=re.IGNORECASE | re.DOTALL)
    no_tags = re.sub(r"<[^>]+>", " ", no_style)
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def extract_developer_email(html_text: str, plain_text: str) -> str:
    candidates = re.findall(r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", html_text, re.IGNORECASE)
    candidates.extend(re.findall(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", plain_text))
    for email in candidates:
        lower = email.lower()
        if any(lower.endswith(d) or f".{d}" in lower for d in IGNORED_EMAIL_DOMAINS):
            continue
        return email
    return ""


def extract_developer_website(html_text: str) -> str:
    patterns = [
        r'<a[^>]+href="(https?://[^"]+)"[^>]*>(?:[^<]|<[^/]|</[^a])*?Website(?:[^<]|<[^/]|</[^a])*?</a>',
        r'Website</[^>]+>\s*<a[^>]+href="(https?://[^"]+)"',
    ]
    for pat in patterns:
        m = re.search(pat, html_text, re.IGNORECASE | re.DOTALL)
        if m:
            url = html.unescape(m.group(1)).strip()
            if "google.com" not in url.lower() and "gstatic.com" not in url.lower():
                return url
    return ""


def extract_category(html_text: str) -> str:
    m = re.search(r'/category/extensions/([^"\'<>\s?]+)', html_text)
    if not m:
        return ""
    slug = m.group(1).strip("/")
    parts = [p.replace("_", " ").replace("-", " ").title() for p in slug.split("/") if p]
    return " / ".join(parts)


def parse_detail_page(ext_id: str, final_url: str, html_text: str, matched_keyword: str) -> dict[str, Any]:
    plain = strip_to_plain_text(html_text)

    raw_title = extract_meta_content(html_text, "og:title")
    if not raw_title:
        title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
        raw_title = html.unescape(title_match.group(1)).strip() if title_match else ""
    name = re.sub(r"\s*-\s*Chrome Web Store\s*$", "", raw_title, flags=re.IGNORECASE).strip()

    description = (
        extract_meta_content(html_text, "og:description")
        or extract_meta_content(html_text, "description")
    )
    icon_url = extract_meta_content(html_text, "og:image")

    users_text = ""
    users_count = 0
    users_match = re.search(r"([\d,]+(?:\+)?)\s+users\b", plain, re.IGNORECASE)
    if users_match:
        users_text = users_match.group(1)
        users_count = parse_short_number(users_text)

    rating = None
    rating_count = 0
    rating_match = re.search(
        r"\b([0-5](?:\.\d)?)\s*\(\s*([\d.,]+[KMB]?)\s*ratings?\s*\)",
        plain,
        re.IGNORECASE,
    )
    if rating_match:
        try:
            rating = round(float(rating_match.group(1)), 2)
        except ValueError:
            rating = None
        rating_count = parse_short_number(rating_match.group(2))
    else:
        alt_rating = re.search(r"\b([0-5](?:\.\d)?)\s+out of 5\b", plain, re.IGNORECASE)
        if alt_rating:
            try:
                rating = round(float(alt_rating.group(1)), 2)
            except ValueError:
                rating = None
        alt_count = re.search(r"\b([\d.,]+[KMB]?)\s*ratings?\b", plain, re.IGNORECASE)
        if alt_count:
            rating_count = parse_short_number(alt_count.group(1))

    is_featured = bool(
        re.search(r"\bFeatured\b", plain)
        or "follows recommended practices for chrome extensions" in plain.lower()
    )

    version_match = re.search(r"\bVersion\s+([0-9][0-9A-Za-z._-]{0,30})", plain)
    version = version_match.group(1).strip() if version_match else ""

    updated_match = re.search(r"\bUpdated\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})", plain)
    updated_date = updated_match.group(1).strip() if updated_match else ""

    size_match = re.search(r"\bSize\s+([\d.,]+\s*(?:KiB|MiB|GiB|KB|MB|GB|B))\b", plain)
    size = size_match.group(1).strip() if size_match else ""

    lang_match = re.search(
        r"\bLanguages?\s+([A-Za-z0-9 ,()+-]{2,60}?)(?=\s+(?:Developer|Publisher|Privacy|See all|Non-trader|Trader))",
        plain,
    )
    languages = lang_match.group(1).strip() if lang_match else ""

    developer_email = extract_developer_email(html_text, plain)
    developer_website = extract_developer_website(html_text)
    category = extract_category(html_text)

    clean_url = final_url.split("?")[0] if final_url else f"https://chromewebstore.google.com/detail/{ext_id}"

    return {
        "extensionId": ext_id,
        "name": name,
        "matchedKeyword": matched_keyword,
        "usersCount": users_count,
        "usersText": users_text,
        "rating": rating,
        "ratingCount": rating_count,
        "isFeatured": is_featured,
        "category": category,
        "version": version,
        "updatedDate": updated_date,
        "size": size,
        "languages": languages,
        "developerEmail": developer_email,
        "developerWebsite": developer_website,
        "description": description[:2000],
        "iconUrl": icon_url,
        "storeUrl": clean_url,
    }


async def fetch_search_ids(
    client: httpx.AsyncClient,
    keyword: str,
) -> tuple[str, list[str]]:
    url = SEARCH_URL_TEMPLATE.format(query=quote(keyword))
    try:
        resp = await client.get(url)
        resp.raise_for_status()
        ids = extract_ids_from_search_html(resp.text or "")
        Actor.log.info(f"Search '{keyword}' found {len(ids)} candidate extension IDs")
        return keyword, ids
    except Exception as exc:
        Actor.log.warning(f"Failed to search keyword '{keyword}': {exc}")
        return keyword, []


async def fetch_extension_detail(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    ext_id: str,
    matched_keyword: str,
) -> dict[str, Any] | None:
    url = DETAIL_URL_TEMPLATE.format(ext_id=ext_id)
    async with semaphore:
        try:
            resp = await client.get(url)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            record = parse_detail_page(ext_id, str(resp.url), resp.text or "", matched_keyword)
            if not record["name"]:
                return None
            return record
        except Exception as exc:
            Actor.log.warning(f"Failed to fetch detail for {ext_id}: {exc}")
            return None


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}

        raw_keywords = actor_input.get("searchKeywords")
        raw_direct = actor_input.get("extensionUrlsOrIds")

        keywords = [str(k).strip() for k in raw_keywords if str(k).strip()] if isinstance(raw_keywords, list) else []
        direct_entries = [str(x).strip() for x in raw_direct if str(x).strip()] if isinstance(raw_direct, list) else []

        if not keywords and not direct_entries:
            keywords = ["crm", "seo"]

        min_users = max(0, int(actor_input.get("minUsers") or 0))
        min_rating = max(0.0, min(float(actor_input.get("minRating") or 0.0), 5.0))
        featured_only = bool(actor_input.get("featuredOnly", False))
        max_items = max(1, min(int(actor_input.get("maxItems") or 50), 1000))

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        cookies = {"CONSENT": "YES+cb.20230531-07-p0.en+FX+999"}

        candidates: list[tuple[str, str]] = []
        seen_ids: set[str] = set()

        for entry in direct_entries:
            ext_id = extract_id_from_entry(entry)
            if ext_id and ext_id not in seen_ids:
                seen_ids.add(ext_id)
                candidates.append((ext_id, "direct"))

        async with httpx.AsyncClient(
            timeout=25.0,
            follow_redirects=True,
            headers=headers,
            cookies=cookies,
        ) as client:
            if keywords:
                search_tasks = [fetch_search_ids(client, kw) for kw in keywords]
                search_results = await asyncio.gather(*search_tasks)
                for kw, ids in search_results:
                    for ext_id in ids:
                        if ext_id not in seen_ids:
                            seen_ids.add(ext_id)
                            candidates.append((ext_id, kw))

            needs_filter = bool(min_users > 0 or min_rating > 0 or featured_only)
            fetch_limit = min(len(candidates), max_items * 3 if needs_filter else max_items)
            selected = candidates[:fetch_limit]

            semaphore = asyncio.Semaphore(5)
            detail_tasks = [
                fetch_extension_detail(client, semaphore, ext_id, kw)
                for ext_id, kw in selected
            ]
            details = await asyncio.gather(*detail_tasks)

        records: list[dict[str, Any]] = []
        for rec in details:
            if not rec:
                continue
            if min_users > 0 and rec["usersCount"] < min_users:
                continue
            if min_rating > 0 and (rec["rating"] is None or rec["rating"] < min_rating):
                continue
            if featured_only and not rec["isFeatured"]:
                continue
            records.append(rec)

        records.sort(key=lambda r: r.get("usersCount") or 0, reverse=True)
        final_records = records[:max_items]

        chunk_size = 100
        for i in range(0, len(final_records), chunk_size):
            await Actor.push_data(final_records[i : i + chunk_size])

        Actor.log.info(
            f"Extraction complete: discovered {len(candidates)} candidate IDs, scanned {len(selected)} detail pages, exported {len(final_records)} extensions."
        )
