import os, re, time, json, urllib.parse
from datetime import datetime, timezone

from dotenv import load_dotenv
from sqlalchemy import create_engine, Column, Integer, Text, DateTime, Float, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import declarative_base, sessionmaker

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

load_dotenv()

DB_URL        = os.environ["DATABASE_URL"]
START_PAGE    = int(os.getenv("START_PAGE", "1"))
MAX_PAGES     = int(os.getenv("MAX_PAGES", "200"))
SLEEP_SECONDS = float(os.getenv("SLEEP_SECONDS", "1.0"))

BASE_LIST_URL = "https://tenders.etimad.sa/Tender/AllTendersForVisitor?PageNumber={page}"

Base = declarative_base()

class EtimadTender(Base):
    __tablename__ = "etimad_tenders"

    id = Column(Integer, primary_key=True)
    stender_id = Column(Text, nullable=False)         # STenderId from URL
    details_url = Column(Text, nullable=False)
    list_url = Column(Text, nullable=False)
    list_page = Column(Integer, nullable=False)

    title = Column(Text, nullable=True)
    tender_number = Column(Text, nullable=True)
    reference_number = Column(Text, nullable=True)

    details_text = Column(Text, nullable=True)        # full body text (for “all info”)
    details_html = Column(Text, nullable=True)        # full HTML (for “all info”)

    raw = Column(JSONB, nullable=False)               # metadata + extracted fields
    scraped_at = Column(DateTime, nullable=False)

    __table_args__ = (UniqueConstraint("stender_id", name="uq_etimad_stender_id"),)

def create_db():
    engine = create_engine(DB_URL, pool_pre_ping=True)
    Base.metadata.create_all(engine)
    return engine

def parse_stender_id(url: str) -> str:
    q = urllib.parse.urlparse(url).query
    params = urllib.parse.parse_qs(q)
    return (params.get("STenderId") or [""])[0]

def extract_field(details_text: str, label_ar: str) -> str | None:
    # Handles common patterns like:
    # "اسم المنافسة\n<value>" or "اسم المنافسة: <value>"
    patterns = [
        rf"{re.escape(label_ar)}\s*[:：]?\s*(.+)",
        rf"{re.escape(label_ar)}\s*\n\s*(.+)",
    ]
    for p in patterns:
        m = re.search(p, details_text)
        if m:
            val = m.group(1).strip()
            # stop at next label-like line if it got too much
            val = val.split("\n")[0].strip()
            return val[:1000]
    return None

def is_human_verification_screen(page) -> bool:
    try:
        body = page.inner_text("body")
    except Exception:
        return False
    body_l = body.lower()
    return ("what code is in the image" in body_l) or ("please enable javascript" in body_l) or ("support id" in body_l)

def wait_for_user_to_solve(page, hint: str):
    print("\n" + "="*80)
    print(hint)
    print("If you see a CAPTCHA / human verification page, solve it in the opened browser.")
    print("Then come back here and press ENTER to continue.")
    print("="*80 + "\n")
    input()

def get_details_links(page) -> list[str]:
    # Grab all tender details links from list page
    js = """
    () => {
      const anchors = Array.from(document.querySelectorAll('a[href*="DetailsForVisitor?STenderId="]'));
      const hrefs = anchors.map(a => a.href).filter(Boolean);
      // de-dup
      return Array.from(new Set(hrefs));
    }
    """
    return page.evaluate(js)

def scrape_details(page, url: str) -> dict:
    page.goto(url, wait_until="domcontentloaded", timeout=60000)

    # If human verification appears again, let user solve again
    if is_human_verification_screen(page):
        wait_for_user_to_solve(page, f"Human verification detected on details page:\n{url}")
        page.goto(url, wait_until="domcontentloaded", timeout=60000)

    # Try to wait a bit for dynamic content
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except PWTimeout:
        pass

    details_text = page.inner_text("body")
    details_html = page.content()

    # Best-effort extraction from Arabic labels (still keep full text/html)
    title = extract_field(details_text, "اسم المنافسة")
    tender_number = extract_field(details_text, "رقم المنافسة")
    reference_number = extract_field(details_text, "الرقم المرجعي")

    return {
        "title": title,
        "tender_number": tender_number,
        "reference_number": reference_number,
        "details_text": details_text,
        "details_html": details_html,
    }

def upsert(session, stender_id: str, details_url: str, list_url: str, list_page: int, data: dict):
    now = datetime.now(timezone.utc)
    row = session.query(EtimadTender).filter_by(stender_id=stender_id).one_or_none()
    payload = {
        "source": "tenders.etimad.sa",
        "stender_id": stender_id,
        "details_url": details_url,
        "list_url": list_url,
        "list_page": list_page,
        "extracted": {
            "title": data.get("title"),
            "tender_number": data.get("tender_number"),
            "reference_number": data.get("reference_number"),
        },
        "scraped_at_utc": now.isoformat(),
    }

    if row is None:
        row = EtimadTender(
            stender_id=stender_id,
            details_url=details_url,
            list_url=list_url,
            list_page=list_page,
            title=data.get("title"),
            tender_number=data.get("tender_number"),
            reference_number=data.get("reference_number"),
            details_text=data.get("details_text"),
            details_html=data.get("details_html"),
            raw=payload,
            scraped_at=now,
        )
        session.add(row)
    else:
        row.details_url = details_url
        row.list_url = list_url
        row.list_page = list_page
        row.title = data.get("title") or row.title
        row.tender_number = data.get("tender_number") or row.tender_number
        row.reference_number = data.get("reference_number") or row.reference_number
        row.details_text = data.get("details_text") or row.details_text
        row.details_html = data.get("details_html") or row.details_html
        row.raw = payload
        row.scraped_at = now

def main():
    engine = create_db()
    Session = sessionmaker(bind=engine)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)  # IMPORTANT: human-in-the-loop
        context = browser.new_context()
        page = context.new_page()

        # Go to first page and let user solve CAPTCHA if shown
        first_url = BASE_LIST_URL.format(page=START_PAGE)
        page.goto(first_url, wait_until="domcontentloaded", timeout=60000)

        if is_human_verification_screen(page):
            wait_for_user_to_solve(page, f"Human verification detected on list page:\n{first_url}")
            page.goto(first_url, wait_until="domcontentloaded", timeout=60000)

        total_new = 0
        seen_stender = set()

        session = Session()
        try:
            empty_pages_in_a_row = 0

            for page_no in range(START_PAGE, START_PAGE + MAX_PAGES):
                list_url = BASE_LIST_URL.format(page=page_no)
                print(f"\n📄 Visiting list page {page_no}: {list_url}")
                page.goto(list_url, wait_until="domcontentloaded", timeout=60000)

                if is_human_verification_screen(page):
                    wait_for_user_to_solve(page, f"Human verification detected on list page:\n{list_url}")
                    page.goto(list_url, wait_until="domcontentloaded", timeout=60000)

                try:
                    page.wait_for_load_state("networkidle", timeout=20000)
                except PWTimeout:
                    pass

                links = get_details_links(page)
                if not links:
                    empty_pages_in_a_row += 1
                    print("⚠️ No details links found on this page.")
                    if empty_pages_in_a_row >= 3:
                        print("Stopping after 3 empty pages in a row.")
                        break
                    continue
                empty_pages_in_a_row = 0

                new_on_page = 0
                for details_url in links:
                    stender_id = parse_stender_id(details_url)
                    if not stender_id:
                        continue
                    if stender_id in seen_stender:
                        continue

                    seen_stender.add(stender_id)

                    # scrape details
                    data = scrape_details(page, details_url)

                    # save
                    upsert(session, stender_id, details_url, list_url, page_no, data)
                    session.commit()

                    new_on_page += 1
                    total_new += 1
                    print(f"✅ Saved: {stender_id} | {data.get('title') or '(no title extracted)'}")

                    time.sleep(SLEEP_SECONDS)

                print(f"✅ Page {page_no} done. New tenders saved: {new_on_page}")

            print(f"\n🎉 Finished. Total tenders saved/updated: {total_new}")

        finally:
            session.close()
            context.close()
            browser.close()

if __name__ == "__main__":
    main()
