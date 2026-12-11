#!/usr/bin/env python
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import pymysql
import requests
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

ETIMAD_BASE = "https://tenders.etimad.sa"
LIST_PATH = "/Tender/AllTendersForVisitor"


@dataclass
class TenderCard:
    tender_number: Optional[str]
    reference_number: Optional[str]
    title: Optional[str]
    agency: Optional[str]
    tender_category: Optional[str]
    tender_activity: Optional[str]
    tender_sub_activity: Optional[str]
    publication_date: Optional[str]
    inquiry_deadline: Optional[str]
    inquiry_deadline_time: Optional[str]
    last_offer_date: Optional[str]
    last_offer_time: Optional[str]
    booklet_value: Optional[str]
    remaining_time: Optional[str]
    details_url: Optional[str]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape Etimad tenders into MySQL.")
    parser.add_argument("--days-back", type=int, default=3, help="How many days back to include.")
    parser.add_argument("--page-size", type=int, default=24, help="Tenders per page.")
    parser.add_argument("--active-only", action="store_true", help="Only keep active tenders.")
    parser.add_argument("--use-playwright", action="store_true", help="Use Playwright for fetching.")
    parser.add_argument("--max-pages", type=int, default=200, help="Safety limit for pagination.")
    return parser.parse_args()


def build_list_url(page_number: int, page_size: int) -> str:
    query = {
        "MultipleSearch": "",
        "TenderCategory": "2",
        "TenderActivityId": "0",
        "ReferenceNumber": "",
        "TenderNumber": "",
        "agency": "",
        "ConditionaBookletRange": "",
        "PublishDateId": "5",
        "LastOfferPresentationDate": "",
        "TenderAreasIdString": "",
        "TenderTypeId": "",
        "TenderSubActivityId": "",
        "AgencyCode": "",
        "FromLastOfferPresentationDateString": "",
        "ToLastOfferPresentationDateString": "",
        "SortDirection": "DESC",
        "Sort": "SubmitionDate",
        "PageSize": str(page_size),
        "IsSearch": "true",
        "PageNumber": str(page_number),
    }
    return f"{ETIMAD_BASE}{LIST_PATH}?{urlencode(query, doseq=True)}"


def fetch_html(url: str, use_playwright: bool) -> str:
    if use_playwright:
        return fetch_with_playwright(url)
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    return response.text


def fetch_with_playwright(url: str) -> str:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(1500)
        content = page.content()
        browser.close()
        return content


def parse_card(card: BeautifulSoup, base_url: str) -> TenderCard:
    def text_or_none(selector: str) -> Optional[str]:
        node = card.select_one(selector)
        return node.get_text(strip=True) if node else None

    title = text_or_none(".tender-title, .tender-name, h3")
    agency = text_or_none(".tender-agency, .agency-name, .tender-organization")
    tender_category = text_or_none(".tender-category")
    tender_activity = text_or_none(".tender-activity")
    tender_sub_activity = text_or_none(".tender-sub-activity")
    tender_number = text_or_none(".tender-number")
    reference_number = text_or_none(".reference-number")
    publication_date = text_or_none(".publish-date, .publication-date")
    inquiry_deadline = text_or_none(".inquiry-deadline")
    inquiry_deadline_time = text_or_none(".inquiry-deadline-time")
    last_offer_date = text_or_none(".last-offer-date")
    last_offer_time = text_or_none(".last-offer-time")
    booklet_value = text_or_none(".booklet-value")
    remaining_time = text_or_none(".remaining-time")

    details_link = card.select_one("a[href*='TenderDetails'], a[href*='Details']")
    details_url = urljoin(base_url, details_link["href"]) if details_link else None

    return TenderCard(
        tender_number=tender_number,
        reference_number=reference_number,
        title=title,
        agency=agency,
        tender_category=tender_category,
        tender_activity=tender_activity,
        tender_sub_activity=tender_sub_activity,
        publication_date=publication_date,
        inquiry_deadline=inquiry_deadline,
        inquiry_deadline_time=inquiry_deadline_time,
        last_offer_date=last_offer_date,
        last_offer_time=last_offer_time,
        booklet_value=booklet_value,
        remaining_time=remaining_time,
        details_url=details_url,
    )


def normalize_date(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = date_parser.parse(value, dayfirst=True, fuzzy=True)
        return parsed.date().isoformat()
    except (ValueError, TypeError):
        return None


def extract_key_value_table(section: BeautifulSoup) -> List[Tuple[str, str]]:
    pairs = []
    for row in section.select("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.select("td, th")]
        if len(cells) >= 2:
            key = cells[-1]
            value = " | ".join(cells[:-1]).strip()
            pairs.append((key, value))
    return pairs


def parse_detail_sections(html: str) -> Tuple[Dict[str, Dict[str, str]], str]:
    soup = BeautifulSoup(html, "html.parser")
    data: Dict[str, Dict[str, str]] = {}

    for section in soup.select(".tender-details-section, .tab-pane, .card"):
        title_node = section.select_one("h3, h4, h5, .section-title, .card-header")
        section_title = title_node.get_text(" ", strip=True) if title_node else "General"
        table_pairs = extract_key_value_table(section)
        if not table_pairs:
            continue
        data.setdefault(section_title, {})
        for key, value in table_pairs:
            if key:
                data[section_title][key] = value

    return data, soup.get_text(" ", strip=True)[:0]


def is_active_tender(detail_data: Dict[str, Dict[str, str]]) -> bool:
    for section in detail_data.values():
        for key, value in section.items():
            if "حالة المنافسة" in key or "Status" in key:
                if "نشطة" in value or "Active" in value or "مفتوحة" in value:
                    return True
                return False
    return True


def get_mysql_connection() -> pymysql.Connection:
    host = os.getenv("MYSQL_HOST", "127.0.0.1")
    port = int(os.getenv("MYSQL_PORT", "3306"))
    user = os.getenv("MYSQL_USER", "root")
    password = os.getenv("MYSQL_PASSWORD", "")
    database = os.getenv("MYSQL_DATABASE", "etimad")
    return pymysql.connect(
        host=host,
        user=user,
        password=password,
        database=database,
        port=port,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def save_tender(
    cursor: pymysql.cursors.Cursor,
    tender: TenderCard,
    detail_data: Dict[str, Dict[str, str]],
) -> None:
    extra_details_json = json.dumps(detail_data, ensure_ascii=False)
    cursor.execute(
        """
        INSERT INTO tenders (
            tender_number,
            reference_number,
            tender_title,
            agency,
            tender_category,
            tender_activity,
            tender_sub_activity,
            publication_date,
            last_offer_date,
            last_offer_time,
            inquiry_deadline_date,
            inquiry_deadline_time,
            tender_type,
            tender_location,
            tender_status,
            booklet_value,
            remaining_time,
            details_url,
            extra_details_json
        )
        VALUES (
            %(tender_number)s,
            %(reference_number)s,
            %(tender_title)s,
            %(agency)s,
            %(tender_category)s,
            %(tender_activity)s,
            %(tender_sub_activity)s,
            %(publication_date)s,
            %(last_offer_date)s,
            %(last_offer_time)s,
            %(inquiry_deadline_date)s,
            %(inquiry_deadline_time)s,
            %(tender_type)s,
            %(tender_location)s,
            %(tender_status)s,
            %(booklet_value)s,
            %(remaining_time)s,
            %(details_url)s,
            %(extra_details_json)s
        )
        ON DUPLICATE KEY UPDATE
            tender_title=VALUES(tender_title),
            agency=VALUES(agency),
            tender_category=VALUES(tender_category),
            tender_activity=VALUES(tender_activity),
            tender_sub_activity=VALUES(tender_sub_activity),
            publication_date=VALUES(publication_date),
            last_offer_date=VALUES(last_offer_date),
            last_offer_time=VALUES(last_offer_time),
            inquiry_deadline_date=VALUES(inquiry_deadline_date),
            inquiry_deadline_time=VALUES(inquiry_deadline_time),
            tender_type=VALUES(tender_type),
            tender_location=VALUES(tender_location),
            tender_status=VALUES(tender_status),
            booklet_value=VALUES(booklet_value),
            remaining_time=VALUES(remaining_time),
            details_url=VALUES(details_url),
            extra_details_json=VALUES(extra_details_json)
        """,
        {
            "tender_number": tender.tender_number,
            "reference_number": tender.reference_number,
            "tender_title": tender.title,
            "agency": tender.agency,
            "tender_category": tender.tender_category,
            "tender_activity": tender.tender_activity,
            "tender_sub_activity": tender.tender_sub_activity,
            "publication_date": normalize_date(tender.publication_date),
            "last_offer_date": normalize_date(tender.last_offer_date),
            "last_offer_time": tender.last_offer_time,
            "inquiry_deadline_date": normalize_date(tender.inquiry_deadline),
            "inquiry_deadline_time": tender.inquiry_deadline_time,
            "tender_type": None,
            "tender_location": None,
            "tender_status": None,
            "booklet_value": tender.booklet_value,
            "remaining_time": tender.remaining_time,
            "details_url": tender.details_url,
            "extra_details_json": extra_details_json,
        },
    )
    cursor.execute(
        "SELECT id FROM tenders WHERE reference_number=%s",
        (tender.reference_number,),
    )
    tender_row = cursor.fetchone()
    if not tender_row:
        return
    tender_id = tender_row["id"]

    cursor.execute("DELETE FROM tender_detail_fields WHERE tender_id=%s", (tender_id,))
    for section_name, fields in detail_data.items():
        for field_name, field_value in fields.items():
            cursor.execute(
                """
                INSERT INTO tender_detail_fields (tender_id, section_name, field_name, field_value)
                VALUES (%s, %s, %s, %s)
                """,
                (tender_id, section_name, field_name, field_value),
            )


def parse_detail_metadata(detail_data: Dict[str, Dict[str, str]]) -> Dict[str, Optional[str]]:
    tender_type = None
    tender_location = None
    tender_status = None

    for section in detail_data.values():
        for key, value in section.items():
            if "نوع المنافسة" in key or "Tender Type" in key:
                tender_type = value
            if "مكان التنفيذ" in key or "Location" in key:
                tender_location = value
            if "حالة المنافسة" in key or "Status" in key:
                tender_status = value
    return {
        "tender_type": tender_type,
        "tender_location": tender_location,
        "tender_status": tender_status,
    }


def update_core_fields(cursor: pymysql.cursors.Cursor, tender_id: int, metadata: Dict[str, Optional[str]]) -> None:
    cursor.execute(
        """
        UPDATE tenders
        SET tender_type=%s, tender_location=%s, tender_status=%s
        WHERE id=%s
        """,
        (
            metadata.get("tender_type"),
            metadata.get("tender_location"),
            metadata.get("tender_status"),
            tender_id,
        ),
    )


def extract_cards(html: str) -> List[BeautifulSoup]:
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".tender-card, .tender-item, .card")
    if cards:
        return cards
    return soup.select("div[class*='tender']")


def parse_cards_from_page(html: str) -> List[TenderCard]:
    cards = extract_cards(html)
    parsed_cards = [parse_card(card, ETIMAD_BASE) for card in cards]
    return [card for card in parsed_cards if card.details_url]


def within_days(date_value: Optional[str], cutoff: datetime) -> bool:
    if not date_value:
        return True
    normalized = normalize_date(date_value)
    if not normalized:
        return True
    dt = datetime.fromisoformat(normalized)
    return dt >= cutoff


def get_tender_id(cursor: pymysql.cursors.Cursor, reference_number: Optional[str]) -> Optional[int]:
    if not reference_number:
        return None
    cursor.execute("SELECT id FROM tenders WHERE reference_number=%s", (reference_number,))
    row = cursor.fetchone()
    if row:
        return int(row["id"])
    return None


def run() -> int:
    args = parse_args()
    cutoff = datetime.now() - timedelta(days=args.days_back)
    conn = get_mysql_connection()
    total_saved = 0

    with conn:
        with conn.cursor() as cursor:
            for page_number in range(1, args.max_pages + 1):
                list_url = build_list_url(page_number, args.page_size)
                try:
                    list_html = fetch_html(list_url, args.use_playwright)
                except Exception as exc:
                    print(f"Failed to fetch list page {page_number}: {exc}")
                    break

                cards = parse_cards_from_page(list_html)
                if not cards:
                    break

                stop_paging = True
                for card in cards:
                    if within_days(card.publication_date, cutoff):
                        stop_paging = False
                    else:
                        continue

                    if not card.details_url:
                        continue

                    try:
                        detail_html = fetch_html(card.details_url, args.use_playwright)
                    except Exception as exc:
                        print(f"Failed to fetch detail page {card.details_url}: {exc}")
                        continue

                    detail_data, _ = parse_detail_sections(detail_html)
                    if args.active_only and not is_active_tender(detail_data):
                        continue

                    save_tender(cursor, card, detail_data)
                    tender_id = get_tender_id(cursor, card.reference_number)
                    if tender_id:
                        metadata = parse_detail_metadata(detail_data)
                        update_core_fields(cursor, tender_id, metadata)
                    total_saved += 1

                if stop_paging:
                    break

    print(f"Saved {total_saved} tenders.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
