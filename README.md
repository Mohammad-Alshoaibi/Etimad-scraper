# Etimad Tenders Scraper & Data Engineering Pipeline

## Project Overview

An end-to-end data extraction and processing pipeline designed to collect, process, and store publicly available government procurement and tender data from Saudi Arabia's Etimad platform (منصة اعتماد).

The project automates the extraction of tender information from dynamically rendered web pages, transforms unstructured website content into structured records, and stores the extracted data in a PostgreSQL database for further analysis, reporting, and business intelligence applications.

The pipeline incorporates error handling, duplicate prevention, pagination, rate-limit handling, and checkpoint-based recovery to improve reliability during large-scale data extraction.

## Project Objectives

- Automate government tender data collection.
- Transform unstructured web data into structured datasets.
- Design and implement a relational database for tender information.
- Prevent duplicate records through database upsert operations.
- Enable resumable and fault-tolerant data extraction.
- Prepare clean datasets for analytics and business intelligence applications.

## Technology Stack

| Technology | Purpose |
|---|---|
| Python | Core programming language |
| Playwright | Browser automation and dynamic web scraping |
| Beautiful Soup | HTML parsing and data extraction |
| PostgreSQL | Relational database management |
| SQLAlchemy | Object-relational mapping and database operations |
| Docker | Containerized database environment |
| Pandas | Data cleaning and transformation |
| OpenPyXL | Excel file generation |
| Psycopg2 | PostgreSQL database connectivity |
| Python-dotenv | Environment variable management |
| JSON | Scraping progress and checkpoint storage |
| CSV / XLSX | Structured data export formats |

## Key Features

### Automated Web Scraping

- Dynamic browser interaction using Playwright.
- Extraction of publicly available government tender information.
- Automated navigation across multiple result pages.
- Support for Arabic-language content.
- Date-based and active-tender filtering.

### Data Processing

- Extraction and transformation of unstructured HTML content.
- Structuring of tender records into database-compatible formats.
- Data cleaning and field organization.
- Preservation of raw source information for traceability.

### Database Integration

- PostgreSQL database hosted in a Docker container.
- SQLAlchemy-based database interaction.
- Unique tender identification using external IDs.
- Upsert operations to insert new records and update existing records.
- Duplicate record prevention.
- Data collection timestamps.

### Reliability and Error Handling

- Checkpoint-based scraping recovery.
- Ability to resume interrupted scraping sessions.
- Failed-page tracking.
- Repeated-page detection.
- Retry mechanisms and backoff for HTTP 429 rate-limit responses.
- Manual CAPTCHA verification when required.

### Data Export

- Export of structured tender records into CSV and Excel files.
- Timestamped dataset exports.
- Preparation of datasets for further analysis and visualization.

## System Architecture

The project follows an ETL (Extract, Transform, Load) architecture:

```text
Etimad Procurement Platform
            |
            v
    Browser Automation
       (Playwright)
            |
            v
      Data Extraction
      (Beautiful Soup)
            |
            v
    Data Transformation
         (Python)
            |
            v
    Database Integration
       (SQLAlchemy)
            |
            v
    PostgreSQL Database
         (Docker)
            |
            v
     Data Export (Pandas)
            |
       +----+----+
       |         |
      CSV      Excel
```

## Extracted Data

| Field | Description |
|---|---|
| External ID | Unique tender identifier |
| Tender Title | Name of the government tender |
| Government Agency | Organization responsible for the tender |
| Tender Status | Current status of the tender |
| Publication Date | Tender publication date |
| Closing Date | Submission deadline |
| Source URL | Original tender source |
| Details URL | Link to tender details, when available |
| Page Number | Source page number |
| Raw Data | Original extracted content |
| Timestamp | Data collection timestamp |

## Project Structure

```text
etimad-scraper/
├── scrape_etimad.py
├── etimad_scrape_resume.py
├── extractors.py
├── models.py
├── db.py
├── export_clean.py
├── resume_state.json
├── failed_pages.txt
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```

## Installation and Setup

### 1. Install Dependencies

```bash
pip install playwright beautifulsoup4 sqlalchemy psycopg2-binary python-dotenv pandas openpyxl
```

### 2. Install Playwright Browser

```bash
python -m playwright install chromium
```

### 3. Set Up PostgreSQL Using Docker

```bash
docker run --name etimad-postgres -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=your_password -e POSTGRES_DB=etimad -p 5432:5432 -d postgres
```

### 4. Configure Environment Variables

Create a `.env` file in the project directory:

```env
DATABASE_URL=postgresql+psycopg2://postgres:your_password@localhost:5432/etimad
```

### 5. Run the Scraper

```bash
python etimad_scrape_resume.py
```

### 6. Export the Collected Data

```bash
python export_clean.py
```

## Potential Use Cases

- Government procurement analytics.
- Tender opportunity identification.
- Market intelligence.
- Business opportunity monitoring.
- Government spending analysis where relevant financial data is available.
- Business intelligence dashboards.
- Historical procurement trend analysis.

## Technical Skills Demonstrated

- Data Engineering
- ETL Pipeline Development
- Web Scraping
- Browser Automation
- Relational Database Design
- SQL and PostgreSQL
- Python Programming
- Data Cleaning and Transformation
- Object-Relational Mapping
- Containerization
- Error Handling and Fault Tolerance
- Data Integration
- Data Quality Management

## Current Limitations

- CAPTCHA verification may require manual intervention.
- Changes to the source website's HTML structure may require updates to extraction logic.
- Website rate limits may affect scraping speed.
- Certain fields may require additional validation and date normalization.

## Future Improvements

- Automated pipeline scheduling using Apache Airflow.
- Incremental data extraction and change detection.
- Integration with Power BI dashboards.
- Automated data quality validation.
- Centralized logging and pipeline monitoring.
- Tender classification using Natural Language Processing.
- REST API for accessing collected tender data.
- Cloud deployment.

## Disclaimer

This project was developed for educational, research, and data engineering portfolio purposes. Data collection should comply with the source platform's terms of use, applicable regulations, and access restrictions.

This project is not officially affiliated with the Etimad platform or the Saudi government.
