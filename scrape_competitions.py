import os, re, json
from dotenv import load_dotenv
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from scrape_etimad_tenders import Base, Competition
from pathlib import Path

DEBUG_DIR = Path("debug_html")
DEBUG_DIR.mkdir(exist_ok=True)

load_dotenv()

DB_URL     = os.environ["DATABASE_URL"]
BASE_URL   = os.environ["BASE_URL"]
START_PAGE = int(os.getenv("START_PAGE", "1"))
END_PAGE   = int(os.getenv("END_PAGE", "9999"))

engine = create_engine(DB_URL, pool_pre_ping=True)
Session = sessionmaker(bind=engine)

CAPTCHA_MARKERS = [
    "What code is in the image",
    "This question is for testing whether you are a human visitor",
    "Please enable JavaScript to view the page content"
]

def is_captcha(content: str) -> bool:
    return any(m.lower() in content.lower() for m in CAPTCHA_MARKERS)

def best_effort_extract(block_text: str) -> dict:
    """
    Site HTML may change. This tries to extract common Arabic-labeled fields from a tender card/row text.
    We also keep raw_text/raw_html so nothing is lost.
    """
    t = " ".join(block_text.split())
    out = {
        "title_ar": None,
        "agency_ar": None,
        "status_ar": None,
        "closing_date_raw": None,
    }

    # Heuristics (adjust as needed after first run)
    # Example patterns: "الجهة" / "الجهة الحكومية" / "آخر موعد" / "الحالة"
    m = re.search(r"(?:الجهة(?:\s+الحكومية)?\s*[:：]\s*)(.+?)(?=\s{2,}|الحالة|آخر موعد|$)", t)
    if m: out["agency_ar"] = m.group(1).strip()

    m = re.search(r"(?:الحالة\s*[:：]\s*)(.+?)(?=\s{2,}|آخر موعد|الجهة|$)", t)
    if m: out["status_ar"] = m.group(1).strip()

    m = re.search(r"(?:آخر\s+موعد(?:\s+لتقديم\s+العروض)?\s*[:：]\s*)(.+?)(?=\s{2,}|الحالة|الجهة|$)", t)
    if m: out["closing_date_raw"] = m.group(1).strip()

    # Title: often the first “strong” line; fallback to first 120 chars
    # (We’ll improve after we see actual DOM.)
    out["title_ar"] = t[:120] if t else None

    return out

def make_external_id(block_text: str, page_number: int, idx: int) -> str:
    """
    Try to find a tender/competition number; otherwise create a stable hash-ish id.
    """
    t = " ".join(block_text.split())

    # Look for a رقـم pattern (very heuristic)
    m = re.search(r"(?:رقم\s*(?:المنافسة|العملية|الطرح)?\s*[:：]?\s*)([A-Za-z0-9\-\/]+)", t)
    if m:
        return m.group(1)

    # Fallback: use page+index+short fingerprint
    fp = re.sub(r"\s+", "", t)[:40]
    return f"p{page_number}_i{idx}_{fp}"

def upsert(session, external_id: str, page_number: int, extracted: dict, raw_text: str, raw_json: dict):
    row = session.query(Competition).filter_by(external_id=external_id).one_or_none()
    if row is None:
        row = Competition(external_id=external_id, raw_json=raw_json)
        session.add(row)

    row.page_number = page_number
    row.title_ar = extracted.get("title_ar")
    row.agency_ar = extracted.get("agency_ar")
    row.status_ar = extracted.get("status_ar")
    row.closing_date_raw = extracted.get("closing_date_raw")
    row.raw_text = raw_text
    row.raw_json = raw_json

def parse_competitions_from_html(html: str) -> list[dict]:
    """
    We don't know exact selectors (blocked via CAPTCHA in non-browser).
    So we parse with flexible heuristics:
    - first try table rows
    - then try repeating "cards"/links
    """
    soup = BeautifulSoup(html, "html.parser")

    blocks = []

    # 1) Table rows
    for tr in soup.select("table tr"):
        txt = tr.get_text(" ", strip=True)
        if txt and len(txt) > 20:
            blocks.append({"kind": "table_row", "text": txt, "html": str(tr)})

    # 2) Cards / list items / anchors
    for el in soup.select("div, li, a"):
        # keep only “chunky” items
        txt = el.get_text(" ", strip=True)
        if txt and 80 <= len(txt) <= 600:
            blocks.append({"kind": el.name, "text": txt, "html": str(el)})

    # De-dup by text
    seen = set()
    uniq = []
    for b in blocks:
        key = b["text"]
        if key not in seen:
            uniq.append(b)
            seen.add(key)

    return uniq

def main():
    Base.metadata.create_all(engine)
    session = Session()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)  # headed so you can solve CAPTCHA
        context = browser.new_context()
        page = context.new_page()

        print("Opening first page. If you see CAPTCHA, solve it manually in the browser window.")
        page.goto(f"{BASE_URL}{START_PAGE}", wait_until="domcontentloaded")

        # Give you time to solve CAPTCHA/login if needed
        input("After the page fully shows the tenders list, press ENTER here to start scraping...")

        for pn in range(START_PAGE, END_PAGE + 1):
            url = f"{BASE_URL}{pn}"
            page.goto(url, wait_until="domcontentloaded")

            html = page.content()
            if is_captcha(html):
                print(f"⚠️ CAPTCHA detected again on page {pn}. Solve it in the browser, then press ENTER.")
                input()
                html = page.content()
                if is_captcha(html):
                    print("❌ Still blocked by CAPTCHA. Stopping.")
                    break

            blocks = parse_competitions_from_html(html)

            if not blocks:
                print(f"ℹ️ No blocks found on page {pn}. Stopping at this page.")
                break

            saved = 0
            for idx, b in enumerate(blocks, start=1):
                extracted = best_effort_extract(b["text"])
                ext_id = make_external_id(b["text"], pn, idx)

                raw_json = {
                    "page": pn,
                    "url": url,
                    "kind": b["kind"],
                    "extracted": extracted,
                    "html_snippet": b["html"][:5000],  # keep small snippet
                }

                upsert(session, ext_id, pn, extracted, b["text"], raw_json)
                saved += 1

            session.commit()
            print(f"✅ Page {pn}: upserted {saved} competition blocks")

        context.close()
        browser.close()

    session.close()
    print("Done.")





if __name__ == "__main__":
    main()
