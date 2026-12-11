import argparse
import json
import re
import sys
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import pymysql
from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


BASE = "https://tenders.etimad.sa"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

START_URL_DEFAULT = (
    "https://tenders.etimad.sa/Tender/AllTendersForVisitor?"
    "&MultipleSearch=&TenderCategory=&ReferenceNumber=&TenderNumber=&agency="
    "&ConditionaBookletRange=&PublishDateId=5&LastOfferPresentationDate=&LastOfferPresentationDate="
    "&TenderAreasIdString=&TenderTypeId=&TenderActivityId=&TenderSubActivityId=&AgencyCode="
    "&FromLastOfferPresentationDateString=&ToLastOfferPresentationDateString=&SortDirection=DESC&Sort=SubmitionDate"
    "&PageSize=24&IsSearch=true&ConditionaBookletRange=&PublishDateId=5&TenderCategory=&PageNumber=1"
)


def log(msg: str) -> None:
    print(msg, flush=True)


def normalize_space(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def fix_url_page(url: str, page_number: int, page_size: int = 24) -> str:
    """Force PageNumber and PageSize in query string."""
    u = urlparse(url)
    qs = parse_qs(u.query, keep_blank_values=True)
    qs["PageNumber"] = [str(page_number)]
    qs["PageSize"] = [str(page_size)]
    new_query = urlencode(qs, doseq=True)
    return urlunparse((u.scheme, u.netloc, u.path, u.params, new_query, u.fragment))


def parse_any_date(s: str) -> Optional[date]:
    """
    Parse common date formats on Etimad pages.
    Accepts e.g. 04-02-2026, 04/02/2026, 2026-02-04, etc.
    """
    s = normalize_space(s)
    if not s:
        return None

    # dd-mm-yyyy or dd/mm/yyyy
    m = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s)
    if m:
        dd, mm, yyyy = m.group(1), m.group(2), m.group(3)
        try:
            return date(int(yyyy), int(mm), int(dd))
        except ValueError:
            pass

    # yyyy-mm-dd or yyyy/mm/dd
    m = re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", s)
    if m:
        yyyy, mm, dd = m.group(1), m.group(2), m.group(3)
        try:
            return date(int(yyyy), int(mm), int(dd))
        except ValueError:
            pass

    # dateutil fallback
    try:
        dt = dateparser.parse(s, dayfirst=True)
        if dt:
            return dt.date()
    except Exception:
        return None

    return None


def mysql_connect(host: str, user: str, password: str, db: str, port: int):
    return pymysql.connect(
        host=host,
        user=user,
        password=password,
        database=db,
        port=port,
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def ensure_schema(conn) -> None:
    ddl = """
    CREATE TABLE IF NOT EXISTS tenders (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        detail_url TEXT NOT NULL,

        title VARCHAR(600) NULL,
        tender_no VARCHAR(120) NULL,
        reference_no VARCHAR(200) NULL,

        publish_date DATE NULL,

        agency VARCHAR(600) NULL,
        tender_status VARCHAR(250) NULL,
        tender_type VARCHAR(250) NULL,
        remaining_time VARCHAR(250) NULL,
        submission_method VARCHAR(250) NULL,

        list_page_json LONGTEXT NULL,
        details_json LONGTEXT NULL,

        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,

        UNIQUE KEY uq_detail_url (detail_url(512)),
        KEY idx_publish_date (publish_date),
        KEY idx_tender_no (tender_no),
        KEY idx_reference_no (reference_no)
    ) CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
    """
    with conn.cursor() as cur:
        cur.execute(ddl)


def upsert_tender(conn, row: Dict) -> None:
    sql = """
    INSERT INTO tenders
    (detail_url, title, tender_no, reference_no, publish_date, agency,
     tender_status, tender_type, remaining_time, submission_method,
     list_page_json, details_json)
    VALUES
    (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON DUPLICATE KEY UPDATE
      title=VALUES(title),
      tender_no=VALUES(tender_no),
      reference_no=VALUES(reference_no),
      publish_date=VALUES(publish_date),
      agency=VALUES(agency),
      tender_status=VALUES(tender_status),
      tender_type=VALUES(tender_type),
      remaining_time=VALUES(remaining_time),
      submission_method=VALUES(submission_method),
      list_page_json=VALUES(list_page_json),
      details_json=VALUES(details_json),
      updated_at=CURRENT_TIMESTAMP
    """
    with conn.cursor() as cur:
        cur.execute(
            sql,
            (
                row.get("detail_url"),
                row.get("title"),
                row.get("tender_no"),
                row.get("reference_no"),
                row.get("publish_date"),
                row.get("agency"),
                row.get("tender_status"),
                row.get("tender_type"),
                row.get("remaining_time"),
                row.get("submission_method"),
                row.get("list_page_json"),
                row.get("details_json"),
            ),
        )


def detect_captcha_or_block(html: str) -> bool:
    t = (html or "").lower()
    if "captcha" in t or "cloudflare" in t or "verify you are human" in t:
        return True
    if "تحقق" in html and "إنسان" in html:
        return True
    return False


def get_page_content(page, url: str, wait_selector: Optional[str], timeout_ms: int) -> str:
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    if wait_selector:
        try:
            page.wait_for_selector(wait_selector, timeout=timeout_ms)
        except PlaywrightTimeoutError:
            pass
    page.wait_for_timeout(1200)
    return page.content()


def extract_kv_tables(soup: BeautifulSoup) -> Dict[str, str]:
    """
    Extract all key/value fields from tables on detail page.
    """
    data: Dict[str, str] = {}

    for tr in soup.select("tr"):
        cells = tr.find_all(["th", "td"])
        if len(cells) >= 2:
            key = normalize_space(cells[0].get_text(" ", strip=True))
            val = normalize_space(cells[-1].get_text(" ", strip=True))
            if key and val:
                data.setdefault(key, val)

    # extra fallback: sometimes label/value are in divs
    for row in soup.select(".row"):
        labels = row.select(".label, .col-form-label, .title, .key")
        values = row.select(".value, .col-value, .content, .val")
        if labels and values:
            k = normalize_space(labels[0].get_text(" ", strip=True))
            v = normalize_space(values[0].get_text(" ", strip=True))
            if k and v:
                data.setdefault(k, v)

    return data


def pick(details: Dict[str, str], *keys: str) -> Optional[str]:
    for k in keys:
        v = details.get(k)
        if v:
            return v
    return None


def guess_common_fields(details: Dict[str, str]) -> Dict[str, Optional[str]]:
    return {
        "title": pick(details, "اسم المنافسة", "اسم المناقصة", "اسم المشروع"),
        "tender_no": pick(details, "رقم المنافسة", "رقم المناقصة"),
        "reference_no": pick(details, "الرقم المرجعي", "رقم مرجعي", "رقم المرجع"),
        "agency": pick(details, "الجهة الحكومية", "الجهة", "الجهة الطارحة"),
        "tender_status": pick(details, "حالة المنافسة", "حالة المناقصة"),
        "tender_type": pick(details, "نوع المنافسة", "نوع المناقصة"),
        "remaining_time": pick(details, "الوقت المتبقي", "الوقت المتبقي لتقديم العروض"),
        "submission_method": pick(details, "طريقة تقديم العروض", "طريقة التقديم"),
    }


def parse_list_cards(html: str) -> List[Dict]:
    """
    Parse list page and return items with:
      - detail_url (DetailsForVisitor?STenderId=...)
      - publish_date (best effort from list page text)
      - plus a dict of list fields (for reference)
    We do NOT rely on exact CSS (Etimad changes). We use heuristics:
      - find DetailsForVisitor links
      - for each link, use its nearest container text to find dates + labels
    """
    soup = BeautifulSoup(html, "html.parser")
    out: List[Dict] = []

    # Find all detail links
    anchors = []
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        if "DetailsForVisitor" in href:
            anchors.append(a)

    seen = set()
    for a in anchors:
        href = a.get("href") or ""
        detail_url = urljoin(BASE, href)

        # De-dup by URL
        if detail_url in seen:
            continue
        seen.add(detail_url)

        # Take a nearby container: walk up a few parents to capture card text
        container = a
        for _ in range(6):
            if container and container.parent:
                container = container.parent
        block_text = normalize_space(container.get_text(" ", strip=True)) if container else ""

        # Find the first date-looking thing in the block
        pub = parse_any_date(block_text)

        item = {
            "detail_url": detail_url,
            "publish_date": pub,  # date or None
            "block_text": block_text[:2000],  # keep some context (optional)
        }
        out.append(item)

    return out


def run(args) -> int:
    log("SCRIPT STARTED")

    conn = mysql_connect(args.mysql_host, args.mysql_user, args.mysql_password, args.mysql_db, args.mysql_port)
    ensure_schema(conn)

    cutoff_date = date.today() - timedelta(days=args.days_back)
    log(f"Scraping last {args.days_back} days only. Cutoff >= {cutoff_date.isoformat()}")
    log(f"Start URL: {args.start_url}")

    total_seen = 0
    total_saved = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless)
        context = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1400, "height": 900})
        page = context.new_page()

        for page_no in range(1, args.max_pages + 1):
            list_url = fix_url_page(args.start_url, page_no, page_size=24)
            log(f"\n=== LIST PAGE {page_no} ===")
            log(list_url)

            html = get_page_content(page, list_url, wait_selector="a", timeout_ms=args.timeout_ms)
            if detect_captcha_or_block(html):
                log("⚠ CAPTCHA/BLOCK detected on LIST page. Keep --headless 0 and solve it in the opened browser.")
                return 2

            cards = parse_list_cards(html)
            log(f"Found {len(cards)} detail links from list page")

            if not cards:
                log("No tenders detected. Stopping.")
                break

            # Keep only 24 (PageSize=24)
            cards = cards[:24]

            for i, item in enumerate(cards, start=1):
                total_seen += 1
                detail_url = item["detail_url"]
                pub = item["publish_date"]

                log(f"  [{i:02d}/{len(cards)}] {detail_url}")

                # Enforce last N days strictly (from list page)
                if not pub:
                    log("    ↳ Could not parse publish date from LIST card => skip (strict last-days rule).")
                    continue

                if pub < cutoff_date:
                    log(f"    ↳ Publish date {pub} older than cutoff => skip.")
                    continue

                # Visit detail page and scrape all key/value fields
                dhtml = get_page_content(page, detail_url, wait_selector="table, tr", timeout_ms=args.timeout_ms)
                if detect_captcha_or_block(dhtml):
                    log("⚠ CAPTCHA/BLOCK detected on DETAIL page. Stop.")
                    return 2

                soup = BeautifulSoup(dhtml, "html.parser")
                details = extract_kv_tables(soup)
                common = guess_common_fields(details)

                row = {
                    "detail_url": detail_url,
                    "title": common.get("title"),
                    "tender_no": common.get("tender_no"),
                    "reference_no": common.get("reference_no"),
                    "publish_date": pub,
                    "agency": common.get("agency"),
                    "tender_status": common.get("tender_status"),
                    "tender_type": common.get("tender_type"),
                    "remaining_time": common.get("remaining_time"),
                    "submission_method": common.get("submission_method"),
                    "list_page_json": json.dumps(
                        {"publish_date": pub.isoformat(), "block_text": item.get("block_text", "")},
                        ensure_ascii=False
                    ),
                    "details_json": json.dumps(details, ensure_ascii=False),
                }

                upsert_tender(conn, row)
                total_saved += 1
                log(f"    ✅ Saved/Updated (publish_date={pub})")

                if args.delay_ms > 0:
                    page.wait_for_timeout(args.delay_ms)

        browser.close()

    log(f"\nDONE. Seen={total_seen} | Saved/Updated={total_saved}")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Scrape Etimad tenders (list + details) into MySQL (XAMPP).")
    ap.add_argument("--start-url", default=START_URL_DEFAULT)
    ap.add_argument("--days-back", type=int, default=3)
    ap.add_argument("--max-pages", type=int, default=10)

    ap.add_argument("--mysql-host", default="127.0.0.1")
    ap.add_argument("--mysql-port", type=int, default=3306)
    ap.add_argument("--mysql-user", default="root")
    ap.add_argument("--mysql-password", default="")
    ap.add_argument("--mysql-db", required=True)

    ap.add_argument("--headless", type=int, default=0)
    ap.add_argument("--timeout-ms", type=int, default=45000)
    ap.add_argument("--delay-ms", type=int, default=600)
    return ap


if __name__ == "__main__":
    parser = build_arg_parser()
    args = parser.parse_args()

    args.headless = bool(int(args.headless))

    try:
        sys.exit(run(args))
    except KeyboardInterrupt:
        log("Interrupted.")
        sys.exit(130)
