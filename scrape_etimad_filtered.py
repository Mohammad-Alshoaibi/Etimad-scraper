import os
import re
import json
import time
import random
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, unquote

import pandas as pd
from bs4 import BeautifulSoup

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from playwright.sync_api import sync_playwright
from playwright._impl._errors import TimeoutError, TargetClosedError, Error as PWError

from db import engine
from scrape_etimad_tenders import Base, Competition, CompetitionPage, CompetitionPageItem

# -----------------------------
# Load .env (BOM-safe)
# -----------------------------
def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip().lstrip("\ufeff"), v.strip().strip('"').strip("'"))

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
load_env(ENV_PATH)

DEBUG_DIR = BASE_DIR / "debug"
DEBUG_DIR.mkdir(exist_ok=True)

START_URL = os.getenv("START_URL", "").strip()
if not START_URL:
    raise RuntimeError("START_URL missing in .env")

TOTAL_PAGES = int(os.getenv("TOTAL_PAGES", "56"))
ITEMS_PER_PAGE = int(os.getenv("ITEMS_PER_PAGE", "24"))

HEADLESS = os.getenv("HEADLESS", "0") == "1"
SLEEP_SECONDS = float(os.getenv("SLEEP_SECONDS", "2.5"))
NAV_TIMEOUT_MS = int(os.getenv("NAV_TIMEOUT_MS", "120000"))
WAIT_LINKS_MS = int(os.getenv("WAIT_LINKS_MS", "45000"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES_PAGE", "10"))

SEEN_OVERLAP_THRESHOLD = float(os.getenv("SEEN_OVERLAP_THRESHOLD", "0.80"))
MIN_ACCEPT_ITEMS = int(os.getenv("MIN_ACCEPT_ITEMS", "20"))

BLOCK_MARKERS = [
    "verify you are human",
    "human verification",
    "captcha",
    "cloudflare",
    "access denied",
    "forbidden",
    "too many requests",
    "request blocked",
    "what code is in the image",
    "please enable javascript",
]

# Query key: unique identifier for this filter set (ignoring PageNumber)
def build_query_key(url: str) -> str:
    u = re.sub(r"([?&])PageNumber=\d+", r"\1PageNumber=1", url)
    return hashlib.sha1(u.encode("utf-8", errors="ignore")).hexdigest()[:16]

QUERY_KEY = build_query_key(START_URL)

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

def clean_text(s: str) -> str:
    return " ".join((s or "").split()).strip()

def normalize_url(u: str) -> str:
    return re.sub(r"\s+", "", (u or "")).strip()

def is_blocked(html: str) -> bool:
    low = (html or "").lower()
    return any(m in low for m in BLOCK_MARKERS)

# IMPORTANT: Extract query param without converting '+' to space
def extract_query_param_raw(url: str, param: str) -> Optional[str]:
    if not url:
        return None
    try:
        q = urlsplit(url).query
        m = re.search(rf"(?:^|&){re.escape(param)}=([^&]+)", q)
        if not m:
            return None
        raw_val = m.group(1)
        val = unquote(raw_val)
        # If spaces appear (from logs), assume they were '+' and fix
        val = val.replace(" ", "+")
        return val
    except Exception:
        return None

def external_id_from_details(details_url: str, raw_text: str) -> str:
    details_url = normalize_url(details_url)
    tid = extract_query_param_raw(details_url, "STenderId") or extract_query_param_raw(details_url, "TenderId")
    if tid:
        return tid
    return "html_" + hashlib.sha1((details_url + "||" + (raw_text or "")).encode("utf-8", errors="ignore")).hexdigest()[:24]

def fingerprint_ids(ids: List[str]) -> str:
    # order-invariant fingerprint so stuck pages are detected even if order changes
    s = "|".join(sorted(ids))
    return hashlib.sha1(s.encode("utf-8", errors="ignore")).hexdigest()

def save_debug(page, pn: int, tag: str) -> None:
    try:
        html = page.content()
        (DEBUG_DIR / f"page_{pn}_{tag}.html").write_text(html, encoding="utf-8", errors="ignore")
    except Exception:
        pass
    try:
        page.screenshot(path=str(DEBUG_DIR / f"page_{pn}_{tag}.png"), full_page=True)
    except Exception:
        pass

def ensure_schema() -> None:
    Base.metadata.create_all(engine)

    # Ensure some columns exist on older competitions table versions
    alters = [
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS details_url TEXT",
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS raw_text TEXT",
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS raw_json TEXT",
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS publish_date_raw TEXT",
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS closing_date_raw TEXT",
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS title_ar TEXT",
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS agency_ar TEXT",
        "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS status_ar TEXT",
    ]
    with engine.begin() as conn:
        for s in alters:
            conn.execute(text(s))

def parse_total_pages_from_html(html: str) -> Optional[int]:
    # Look for PageNumber=xx links and take max
    nums = [int(x) for x in re.findall(r"PageNumber=(\d+)", html or "")]
    if nums:
        return max(nums)
    return None

def parse_cards_from_html(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.find_all("a", href=True)

    cards: List[Dict[str, Any]] = []
    for a in anchors:
        href = a.get("href") or ""
        if "detailsforvisitor" not in href.lower():
            continue

        if href.startswith("/"):
            abs_url = "https://tenders.etimad.sa" + href
        elif href.startswith("http"):
            abs_url = href
        else:
            abs_url = "https://tenders.etimad.sa/" + href

        abs_url = normalize_url(abs_url)

        # climb parents to get full card text
        node = a
        best = a
        best_len = len(clean_text(a.get_text(" ", strip=True)))
        for _ in range(10):
            node = node.parent
            if not getattr(node, "name", None):
                break
            if node.name not in ("div", "li", "section", "article", "tr"):
                continue
            txt = clean_text(node.get_text(" ", strip=True))
            if len(txt) > best_len:
                best = node
                best_len = len(txt)

        txt = clean_text(best.get_text(" ", strip=True))
        if txt and len(txt) > 40:
            cards.append({"details_url": abs_url, "raw_text": txt})

    # dedup by details_url
    seen = set()
    uniq = []
    for c in cards:
        if c["details_url"] in seen:
            continue
        uniq.append(c)
        seen.add(c["details_url"])
    return uniq

def parse_publish_date(raw_text: str) -> Optional[str]:
    m = re.search(r"تاريخ\s+النشر\s*:\s*(\d{4}-\d{2}-\d{2})", raw_text or "")
    return m.group(1) if m else None

def parse_status(raw_text: str) -> Optional[str]:
    # very light heuristic based on common tender type phrases
    candidates = [
        "منافسة عامة",
        "شراء مباشر",
        "المزايدة العكسية الالكترونية",
        "منافسة",
        "مزايدة",
    ]
    for c in candidates:
        if c in (raw_text or ""):
            return c
    return None

def build_url(page_number: int) -> str:
    # replace PageNumber=... with target page
    if "PageNumber=" in START_URL:
        return re.sub(r"(PageNumber=)\d+", rf"\g<1>{page_number}", START_URL)
    sep = "&" if "?" in START_URL else "?"
    return f"{START_URL}{sep}PageNumber={page_number}"

def wait_for_cards(page) -> None:
    page.wait_for_function(
        """() => document.querySelectorAll('a[href*="DetailsForVisitor"], a[href*="detailsforvisitor"]').length >= 1""",
        timeout=WAIT_LINKS_MS
    )

def block_heavy_resources(context):
    def _route(route, request):
        if request.resource_type in ("image", "font", "media"):
            return route.abort()
        return route.continue_()
    try:
        context.route("**/*", _route)
    except Exception:
        pass

def page_already_done(pn: int) -> bool:
    with engine.begin() as conn:
        r = conn.execute(
            text("""SELECT row_count, fingerprint FROM competition_pages
                    WHERE query_key=:q AND page_number=:p"""),
            {"q": QUERY_KEY, "p": pn},
        ).mappings().first()
    if not r:
        return False
    # if we saved a fingerprint and got a reasonable number of rows, treat as done
    return (r["fingerprint"] is not None) and (int(r["row_count"] or 0) >= MIN_ACCEPT_ITEMS or pn == TOTAL_PAGES)

def mark_page(pn: int, url: str, fp: Optional[str], row_count: int, note: str) -> None:
    stmt = insert(CompetitionPage).values(
        query_key=QUERY_KEY,
        page_number=pn,
        url=url,
        fingerprint=fp,
        row_count=row_count,
        note=note,
        scraped_at=now_utc(),
    ).on_conflict_do_update(
        index_elements=[CompetitionPage.query_key, CompetitionPage.page_number],
        set_={
            "url": url,
            "fingerprint": fp,
            "row_count": row_count,
            "note": note,
            "scraped_at": now_utc(),
        },
    )
    with engine.begin() as conn:
        conn.execute(stmt)

def fingerprint_seen_elsewhere(fp: str, pn: int) -> Optional[int]:
    with engine.begin() as conn:
        r = conn.execute(
            text("""SELECT page_number FROM competition_pages
                    WHERE query_key=:q AND fingerprint=:f AND page_number<>:p
                    LIMIT 1"""),
            {"q": QUERY_KEY, "f": fp, "p": pn},
        ).mappings().first()
    return int(r["page_number"]) if r else None

def upsert_competitions(rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    stmt = insert(Competition).values(rows).on_conflict_do_update(
        index_elements=[Competition.external_id],
        set_={
            "title_ar": insert(Competition).excluded.title_ar,
            "agency_ar": insert(Competition).excluded.agency_ar,
            "status_ar": insert(Competition).excluded.status_ar,
            "publish_date_raw": insert(Competition).excluded.publish_date_raw,
            "closing_date_raw": insert(Competition).excluded.closing_date_raw,
            "details_url": insert(Competition).excluded.details_url,
            "raw_text": insert(Competition).excluded.raw_text,
            "raw_json": insert(Competition).excluded.raw_json,
            "updated_at": now_utc(),
        },
    )
    with engine.begin() as conn:
        conn.execute(stmt)

def insert_page_items(pn: int, external_ids: List[str]) -> None:
    if not external_ids:
        return
    values = [{"query_key": QUERY_KEY, "page_number": pn, "external_id": eid} for eid in external_ids]
    stmt = insert(CompetitionPageItem).values(values).on_conflict_do_nothing(
        index_elements=[CompetitionPageItem.query_key, CompetitionPageItem.page_number, CompetitionPageItem.external_id]
    )
    with engine.begin() as conn:
        conn.execute(stmt)

def export_query_to_files() -> Tuple[Path, Path]:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_xlsx = BASE_DIR / f"competitions_FILTERED_{QUERY_KEY}_{ts}.xlsx"
    out_csv  = BASE_DIR / f"competitions_FILTERED_{QUERY_KEY}_{ts}.csv"

    sql = text("""
        SELECT
          c.external_id,
          c.title_ar,
          c.agency_ar,
          c.status_ar,
          c.publish_date_raw,
          c.closing_date_raw,
          c.details_url,
          i.page_number,
          c.updated_at,
          c.raw_text
        FROM competitions c
        JOIN competition_page_items i
          ON i.external_id = c.external_id
        WHERE i.query_key = :q
        ORDER BY i.page_number ASC, c.updated_at DESC;
    """)

    df = pd.read_sql(sql, engine, params={"q": QUERY_KEY})

    df = df.rename(columns={
        "external_id": "external_id",
        "title_ar": "اسم المنافسة (محاولة)",
        "agency_ar": "الجهة (محاولة)",
        "status_ar": "النوع/الحالة (محاولة)",
        "publish_date_raw": "تاريخ النشر",
        "closing_date_raw": "آخر موعد (إن وجد)",
        "details_url": "رابط التفاصيل",
        "page_number": "رقم الصفحة",
        "updated_at": "آخر تحديث",
        "raw_text": "نص البطاقة (كامل)",
    })

    df.to_csv(out_csv, index=False, encoding="utf-8-sig")
    df.to_excel(out_xlsx, index=False)

    print("\n✅ Exported:")
    print("Excel:", out_xlsx.resolve())
    print("CSV  :", out_csv.resolve())
    print("Rows :", len(df))
    print("Unique tenders:", df["external_id"].nunique() if "external_id" in df else "n/a")
    print("Pages:", df["رقم الصفحة"].nunique() if "رقم الصفحة" in df else "n/a")
    return out_xlsx, out_csv

def main():
    ensure_schema()

    print(f"QUERY_KEY={QUERY_KEY}")
    print(f"Configured TOTAL_PAGES={TOTAL_PAGES}, ITEMS_PER_PAGE={ITEMS_PER_PAGE}, MIN_ACCEPT_ITEMS={MIN_ACCEPT_ITEMS}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context(locale="ar-SA", timezone_id="Asia/Riyadh")
        block_heavy_resources(context)
        page = context.new_page()

        # Open start URL so user can solve verification once
        page.goto(build_url(1), wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        input("⚠ If you see verification/CAPTCHA, solve it in the browser, then press ENTER here...")

        # auto-detect total pages (best effort)
        try:
            wait_for_cards(page)
        except Exception:
            pass
        try:
            html0 = page.content()
            tp = parse_total_pages_from_html(html0)
            if tp and tp != TOTAL_PAGES:
                print(f"ℹ Detected total pages from HTML: {tp} (your .env says {TOTAL_PAGES})")
        except Exception:
            pass

        seen_ids_global = set()
        fingerprints_global: Dict[str, int] = {}

        for pn in range(1, TOTAL_PAGES + 1):
            if page_already_done(pn):
                print(f"⏭ Page {pn}: already marked done in DB, skipping.")
                continue

            url = build_url(pn)
            ok = False

            for attempt in range(1, MAX_RETRIES + 1):
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)

                    try:
                        wait_for_cards(page)
                    except Exception:
                        pass

                    html = page.content()
                    if not html or is_blocked(html):
                        save_debug(page, pn, f"blocked_a{attempt}")
                        mark_page(pn, url, None, 0, "blocked")
                        print(f"⚠ Page {pn}: blocked/verification page detected. Solve in browser then press ENTER.")
                        input()
                        continue

                    cards = parse_cards_from_html(html)
                    if not cards:
                        save_debug(page, pn, f"nocards_a{attempt}")
                        print(f"⚠ Page {pn}: 0 cards (attempt {attempt}) -> retry with backoff")
                        time.sleep(2 + attempt * 2)
                        continue

                    # take up to ITEMS_PER_PAGE but accept fewer on last page
                    cards = cards[:ITEMS_PER_PAGE]
                    ids = []
                    rows = []

                    for c in cards:
                        details_url = normalize_url(c["details_url"])
                        raw_text = c["raw_text"]
                        ext_id = external_id_from_details(details_url, raw_text)
                        ids.append(ext_id)

                        rows.append({
                            "external_id": ext_id,
                            "title_ar": None,
                            "agency_ar": None,
                            "status_ar": parse_status(raw_text),
                            "publish_date_raw": parse_publish_date(raw_text),
                            "closing_date_raw": None,
                            "details_url": details_url,
                            "raw_text": raw_text,
                            "raw_json": json.dumps({
                                "query_key": QUERY_KEY,
                                "page_number": pn,
                                "url": url,
                                "attempt": attempt,
                            }, ensure_ascii=False),
                            "updated_at": now_utc(),
                        })

                    fp = fingerprint_ids(ids)
                    overlap = (sum(1 for x in ids if x in seen_ids_global) / max(1, len(ids)))

                    # STUCK DETECTION RULES:
                    # 1) fingerprint already seen on another page
                    seen_page = fingerprints_global.get(fp)
                    if seen_page is None:
                        # also check DB (in case of resume/re-run)
                        seen_db = fingerprint_seen_elsewhere(fp, pn)
                        if seen_db is not None:
                            seen_page = seen_db

                    # 2) too much overlap with previously scraped ids in this run
                    stuck = False
                    stuck_reason = ""
                    if seen_page is not None and seen_page != pn:
                        stuck = True
                        stuck_reason = f"fingerprint repeated (also on page {seen_page})"
                    elif overlap >= SEEN_OVERLAP_THRESHOLD and pn > 1:
                        stuck = True
                        stuck_reason = f"high overlap {overlap:.0%} with already-seen IDs"

                    # 3) too few items (except last page)
                    if pn != TOTAL_PAGES and len(ids) < MIN_ACCEPT_ITEMS:
                        stuck = True
                        stuck_reason = f"too few items ({len(ids)})"

                    if stuck:
                        save_debug(page, pn, f"stuck_a{attempt}")
                        mark_page(pn, url, fp, len(ids), f"stuck: {stuck_reason}")
                        print(f"🛑 Page {pn}: STUCK detected -> {stuck_reason}")
                        print("   Fix: Solve verification if shown, then press ENTER to retry this same page.")
                        input()
                        # optionally reset cookies if it keeps happening
                        try:
                            context.clear_cookies()
                        except Exception:
                            pass
                        continue

                    # page looks good: write to DB
                    upsert_competitions(rows)
                    insert_page_items(pn, ids)

                    mark_page(pn, url, fp, len(ids), "ok")
                    fingerprints_global[fp] = pn
                    for x in ids:
                        seen_ids_global.add(x)

                    print(f"✅ Page {pn}: stored {len(ids)} tenders | overlap {overlap:.0%}")
                    ok = True
                    time.sleep(SLEEP_SECONDS + random.random())
                    break

                except (TimeoutError, TargetClosedError, PWError) as e:
                    msg = str(e)
                    save_debug(page, pn, f"err_a{attempt}")
                    print(f"⚠ Page {pn}: Playwright error (attempt {attempt}): {msg}")

                    # backoff
                    time.sleep(min(60, 3 * attempt + random.random() * 2))

                    # if browser died, restart context
                    if "closed" in msg.lower() or "Target page" in msg:
                        try:
                            context.close()
                            browser.close()
                        except Exception:
                            pass
                        browser = p.chromium.launch(headless=HEADLESS)
                        context = browser.new_context(locale="ar-SA", timezone_id="Asia/Riyadh")
                        block_heavy_resources(context)
                        page = context.new_page()
                        page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                        input("Browser restarted. If verification appears, solve it then press ENTER...")
                    continue

            if not ok:
                print(f"❌ Page {pn}: failed after {MAX_RETRIES} attempts. Marking as failed (not done).")
                mark_page(pn, url, None, 0, "failed")

        try:
            context.close()
            browser.close()
        except Exception:
            pass

    print("\nDone scraping. Exporting filtered results...")
    export_query_to_files()

if __name__ == "__main__":
    main()
