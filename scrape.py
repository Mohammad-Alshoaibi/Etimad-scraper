import os, re, time, hashlib
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from typing import Any, Dict, List, Tuple, Optional

from playwright.sync_api import sync_playwright, TimeoutError as PwTimeout

START_URL = os.environ.get("START_URL", "").strip()
PAGES_TO_SCRAPE = int(os.environ.get("PAGES_TO_SCRAPE", "3"))
HEADLESS = os.environ.get("HEADLESS", "1").strip() in ("1", "true", "True")
DELAY_PAGES = int(os.environ.get("DELAY_BETWEEN_PAGES_SECONDS", "8"))
DELAY_DETAILS = int(os.environ.get("DELAY_BETWEEN_DETAILS_SECONDS", "2"))

if not START_URL:
    raise RuntimeError("START_URL missing (set it in .env)")

CARD_LINK_RE = re.compile(r"DetailsForVisitor\?STenderId=", re.IGNORECASE)

def set_page_number(url: str, page_num: int) -> str:
    u = urlparse(url)
    qs = parse_qs(u.query, keep_blank_values=True)
    qs["PageNumber"] = [str(page_num)]
    new_q = urlencode(qs, doseq=True)
    return urlunparse((u.scheme, u.netloc, u.path, u.params, new_q, u.fragment))

def extract_external_id(details_url: str) -> str:
    u = urlparse(details_url)
    qs = parse_qs(u.query, keep_blank_values=True)
    st = qs.get("STenderId", [""])[0].strip()
    if not st:
        # fallback to hash
        return hashlib.sha256(details_url.encode("utf-8", "ignore")).hexdigest()
    return st

def normalize_text(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s

def fingerprint(items: List[Dict[str, Any]]) -> str:
    # stable “list fingerprint” to detect repeated pages
    key = "|".join(sorted([i.get("external_id","") for i in items if i.get("external_id")]))
    return hashlib.sha256(key.encode("utf-8", "ignore")).hexdigest()

def collect_list_items(page) -> List[Dict[str, Any]]:
    # Heuristic: collect all anchors that go to DetailsForVisitor
    anchors = page.locator("a").all()
    found = []
    for a in anchors:
        try:
            href = a.get_attribute("href") or ""
            if not href:
                continue
            if "DetailsForVisitor" not in href:
                continue
            if href.startswith("/"):
                href = "https://tenders.etimad.sa" + href
            if "tenders.etimad.sa" not in href:
                continue

            ext_id = extract_external_id(href)

            # Best-effort: card container text
            # Walk up a couple levels to capture the visible summary
            card_text = ""
            try:
                card_text = a.locator("xpath=ancestor::*[self::div or self::li][1]").inner_text(timeout=1000)
            except Exception:
                try:
                    card_text = a.inner_text(timeout=500)
                except Exception:
                    card_text = ""

            title = normalize_text(card_text)[:5000] if card_text else None
            found.append({
                "external_id": ext_id,
                "details_url": href,
                "raw_list_text": card_text,
                "title_guess": title,
            })
        except Exception:
            continue

    # Dedup by external_id
    uniq = {}
    for x in found:
        uniq[x["external_id"]] = x
    return list(uniq.values())

def extract_kv_from_details(page) -> Tuple[Dict[str, str], List[Dict[str, str]], str]:
    """
    Returns:
      fields: dict key->value (best-effort)
      attachments: list of {name,url}
      raw_text: full visible text
    """
    raw = ""
    try:
        raw = page.locator("body").inner_text(timeout=5000)
    except Exception:
        raw = ""

    fields: Dict[str, str] = {}
    attachments: List[Dict[str, str]] = []

    # Strategy A: common label/value structures (dt/dd, table rows, etc.)
    # 1) dt/dd
    try:
        dts = page.locator("dt").all()
        for dt in dts:
            k = normalize_text(dt.inner_text(timeout=500))
            if not k:
                continue
            dd = dt.locator("xpath=following-sibling::dd[1]")
            v = ""
            try:
                v = normalize_text(dd.inner_text(timeout=500))
            except Exception:
                v = ""
            if k and v:
                fields[k] = v
    except Exception:
        pass

    # 2) table rows
    try:
        rows = page.locator("table tr").all()
        for tr in rows:
            tds = tr.locator("td").all()
            if len(tds) >= 2:
                k = normalize_text(tds[0].inner_text(timeout=300))
                v = normalize_text(tds[1].inner_text(timeout=300))
                if k and v and len(k) <= 120:
                    fields.setdefault(k, v)
    except Exception:
        pass

    # Strategy B: generic “Label : Value” from raw text lines
    for line in (raw or "").splitlines():
        line = line.strip()
        if ":" in line and len(line) < 400:
            parts = [p.strip() for p in line.split(":", 1)]
            if len(parts) == 2:
                k, v = parts
                k = normalize_text(k)
                v = normalize_text(v)
                if k and v and len(k) <= 120:
                    fields.setdefault(k, v)

    # Attachments: all links that look like docs/downloads
    try:
        links = page.locator("a[href]").all()
        for a in links:
            href = a.get_attribute("href") or ""
            if not href:
                continue
            text = ""
            try:
                text = normalize_text(a.inner_text(timeout=200))
            except Exception:
                text = ""
            if href.startswith("/"):
                href = "https://tenders.etimad.sa" + href

            # Heuristic: keep pdf/doc/xls/zip or any “Download”
            if re.search(r"\.(pdf|doc|docx|xls|xlsx|zip|rar)(\?|$)", href, re.IGNORECASE) or "download" in href.lower():
                attachments.append({"name": text or None, "url": href})
    except Exception:
        pass

    # Dedup attachments by url
    seen = set()
    uniq_att = []
    for a in attachments:
        u = a["url"]
        if u in seen:
            continue
        seen.add(u)
        uniq_att.append(a)

    return fields, uniq_att, raw

def scrape_latest_pages() -> Dict[str, Any]:
    """
    Scrapes PageNumber=1..PAGES_TO_SCRAPE from START_URL and each tender details page.
    Returns in-memory result; caller persists to DB.
    """
    results: Dict[str, Any] = {"pages": [], "tenders": []}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        ctx = browser.new_context()
        page = ctx.new_page()

        # Open page 1 first (user may need to solve CAPTCHA if HEADLESS=0)
        page.goto(set_page_number(START_URL, 1), wait_until="domcontentloaded", timeout=120000)

        prev_fp = None
        for pn in range(1, PAGES_TO_SCRAPE + 1):
            url = set_page_number(START_URL, pn)
            page.goto(url, wait_until="domcontentloaded", timeout=120000)

            time.sleep(2)
            items = collect_list_items(page)

            # Detect stuck page (repeated list)
            fp = fingerprint(items)
            if prev_fp is not None and fp == prev_fp:
                # Do not attempt CAPTCHA bypass; just report clearly
                raise RuntimeError(
                    f"STUCK/REPEATED DATA: Page {pn} returned the SAME tender list as page {pn-1}. "
                    f"Likely rate limit/quota or verification. Try again later or run with HEADLESS=0 and solve CAPTCHA."
                )
            prev_fp = fp

            results["pages"].append({"page_number": pn, "url": url, "count": len(items)})

            # Visit each tender details and extract full details
            for it in items:
                details_url = it["details_url"]
                ext_id = it["external_id"]

                # open details
                try:
                    page.goto(details_url, wait_until="domcontentloaded", timeout=120000)
                except PwTimeout:
                    # try one reload
                    page.reload(wait_until="domcontentloaded", timeout=120000)

                fields, attachments, raw_details = extract_kv_from_details(page)

                results["tenders"].append({
                    "external_id": ext_id,
                    "list_page_number": pn,
                    "list_url": url,
                    "details_url": details_url,
                    "title_guess": it.get("title_guess"),
                    "raw_list_text": it.get("raw_list_text"),
                    "raw_details_text": raw_details,
                    "fields": fields,
                    "attachments": attachments,
                })

                time.sleep(max(0, DELAY_DETAILS))

            time.sleep(max(0, DELAY_PAGES))

        ctx.close()
        browser.close()

    return results
