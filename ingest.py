import os
import time
import requests
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from scrape_etimad_tenders import Base, Tender, TenderDocument

load_dotenv()

DB_URL = os.environ["DATABASE_URL"]
BASE_URL = os.environ["ETIMAD_API_BASE_URL"].rstrip("/")
TENDERS_PATH = os.environ["ETIMAD_API_TENDERS_PATH"]
API_KEY = os.environ["ETIMAD_API_KEY"]
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "50"))

engine = create_engine(DB_URL, pool_pre_ping=True)
Session = sessionmaker(bind=engine)

def create_tables():
    Base.metadata.create_all(engine)

def fetch_tenders_page(page: int) -> dict:
    """
    IMPORTANT: Replace params/shape to match Etimad Swagger.
    """
    url = f"{BASE_URL}{TENDERS_PATH}"
    headers = {"Authorization": f"Bearer {API_KEY}", "Accept": "application/json"}  # per portal docs example :contentReference[oaicite:5]{index=5}
    params = {"page": page, "pageSize": PAGE_SIZE}

    r = requests.get(url, headers=headers, params=params, timeout=60)
    r.raise_for_status()
    return r.json()

def upsert_tender(session, item: dict):
    # Map these keys according to the real API response fields
    external_id = str(item.get("id") or item.get("tenderId") or item.get("referenceNo"))
    if not external_id:
        return

    tender = session.query(Tender).filter_by(external_id=external_id).one_or_none()
    if tender is None:
        tender = Tender(external_id=external_id, raw=item)
        session.add(tender)

    tender.title = item.get("title") or item.get("name")
    tender.status = item.get("status")
    tender.entity = item.get("entity") or item.get("agency")
    tender.activity = item.get("activity")
    tender.region = item.get("region")
    tender.details_url = item.get("detailsUrl") or item.get("url")
    tender.is_active = item.get("isActive")

    tender.raw = item  # always keep latest raw payload

    # Documents/attachments (if the API returns them)
    docs = item.get("documents") or item.get("attachments") or []
    if isinstance(docs, list):
        # simple refresh strategy
        tender.documents.clear()
        for d in docs:
            tender.documents.append(
                TenderDocument(
                    tender_external_id=external_id,
                    name=d.get("name") or d.get("fileName"),
                    url=d.get("url") or d.get("downloadUrl"),
                    doc_type=d.get("type"),
                    raw=d,
                )
            )

def main():
    create_tables()
    session = Session()

    page = 1
    total_saved = 0

    try:
        while True:
            payload = fetch_tenders_page(page)

            # Adjust these keys based on Swagger response:
            items = payload.get("items") or payload.get("data") or payload.get("results") or []
            if not items:
                break

            for item in items:
                upsert_tender(session, item)

            session.commit()
            total_saved += len(items)
            print(f"✅ Page {page}: saved/updated {len(items)} tenders (total {total_saved})")

            page += 1
            time.sleep(0.5)  # be polite / rate-limit
    finally:
        session.close()

if __name__ == "__main__":
    main()
