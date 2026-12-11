import os
import pymysql

def main():
    host = os.getenv("MYSQL_HOST", "127.0.0.1")
    port = int(os.getenv("MYSQL_PORT", "3306"))
    user = os.getenv("MYSQL_USER", "root")
    password = os.getenv("MYSQL_PASSWORD", "")
    database = os.getenv("MYSQL_DATABASE", "etimad")

    conn = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )

    try:
        with conn.cursor() as cur:
            # Add column if missing
            cur.execute("""
                SELECT COUNT(*) AS c
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'tenders'
                  AND COLUMN_NAME = 'tender_number'
            """)
            col_exists = int(cur.fetchone()["c"])

            if col_exists == 0:
                print("Adding column tenders.tender_number ...")
                cur.execute("ALTER TABLE tenders ADD COLUMN tender_number VARCHAR(100) NULL")
            else:
                print("Column already exists: tenders.tender_number")

            # Add index if missing (optional)
            cur.execute("""
                SELECT COUNT(*) AS c
                FROM INFORMATION_SCHEMA.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'tenders'
                  AND INDEX_NAME = 'idx_tenders_tender_number'
            """)
            idx_exists = int(cur.fetchone()["c"])

            if idx_exists == 0:
                print("Creating index idx_tenders_tender_number ...")
                cur.execute("CREATE INDEX idx_tenders_tender_number ON tenders (tender_number)")
            else:
                print("Index already exists: idx_tenders_tender_number")

        print("✅ DB patch applied successfully.")
    finally:
        conn.close()

if __name__ == "__main__":
    main()
