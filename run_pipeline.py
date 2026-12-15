import argparse
import gzip
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from pipeline import queries
from pipeline.utils import (DELTA_FILE_PATTERN, Settings, connect_to_database, create_http_session,
                            http_timeout, load_settings, new_watermark, parse_delta_index, parse_product,
                            select_new_files, setup_logging)

log = logging.getLogger("pipeline")
DATASET = "openfoodfacts"


def read_watermark(connection) -> datetime | None:
    row = connection.execute(queries.READ_WATERMARK, {"dataset": DATASET}).fetchone()
    return row[0] if row else None


def download_file(session, settings: Settings, file_name: str) -> Path:
    """Stream the gzip file to raw/ byte-for-byte, plus a small .meta.json describing the download."""
    fetched_at = datetime.now(timezone.utc)
    folder = settings.raw_dir / DATASET / f"extract_date={fetched_at:%Y-%m-%d}"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / file_name
    url = f"{settings.base_url}/{file_name}"

    with session.get(url, stream=True, timeout=http_timeout(settings)) as response:
        response.raise_for_status()
        partial = target.with_suffix(".part")
        with partial.open("wb") as out:
            for chunk in response.iter_content(chunk_size=1 << 20):
                out.write(chunk)
        partial.rename(target)       # only complete files ever appear in raw/

    target.with_name(file_name + ".meta.json").write_text(json.dumps({
        "url": url, "http_status": response.status_code, "bytes": target.stat().st_size,
        "fetched_at": fetched_at.isoformat(),
    }, indent=2))
    return target


def load_file(connection, path: Path) -> tuple[int, int]:
    """Parse one delta file into bronze and move the watermark, in one transaction. Returns (received, inserted)."""
    file_end = int(DELTA_FILE_PATTERN.match(path.name)[2])
    rows = []
    with gzip.open(path, "rt", encoding="utf-8") as lines:
        for line in lines:
            product = parse_product(json.loads(line), path.name)
            if product:
                rows.append(product)

    with connection.transaction(), connection.cursor() as cursor:
        cursor.executemany(queries.INSERT_BRONZE, rows)
        inserted = cursor.rowcount
        current = read_watermark(connection)
        cursor.execute(queries.SAVE_WATERMARK, {"dataset": DATASET, "last_loaded": new_watermark(current, file_end)})
    log.info("loaded %s: %d products received, %d new rows", path.name, len(rows), inserted)
    return len(rows), inserted


def extract(connection, settings: Settings, end_limit: datetime | None):
    """Yield each new delta file once it is saved in raw/, oldest first so the watermark only moves forward."""
    session = create_http_session(settings)
    response = session.get(settings.index_url, timeout=http_timeout(settings))
    response.raise_for_status()

    watermark = read_watermark(connection)
    files = select_new_files(parse_delta_index(response.text), watermark, settings.backfill_files, end_limit)
    log.info("watermark=%s, %d new delta file(s) to download", watermark, len(files))

    for file_name, _, _ in files:
        log.info("downloading %s", file_name)
        yield download_file(session, settings, file_name)


def main() -> int:
    parser = argparse.ArgumentParser(description="Open Food Facts product feed pipeline")
    parser.add_argument("--end", type=lambda text: datetime.fromisoformat(text).astimezone(timezone.utc),
                        help="ignore delta files ending after this UTC time")
    parser.add_argument("--replay", action="store_true", help="reload files already saved in raw/")
    args = parser.parse_args()

    settings = load_settings()
    run_id = uuid.uuid4().hex[:8]
    setup_logging(settings.log_dir, run_id)
    stats = {"run_id": run_id, "status": "failed", "files_loaded": 0, "rows_received": 0, "rows_inserted": 0}

    connection = connect_to_database(settings.database_url)
    try:
        log.info("step 1/5 create tables")
        connection.execute(queries.CREATE_TABLES)
        connection.execute(queries.START_RUN, {"run_id": run_id})

        log.info("step 2/5 extract and load bronze (%s)", "replay from raw/" if args.replay else "download")
        files = (sorted(settings.raw_dir.glob(f"{DATASET}/extract_date=/.json.gz"), key=lambda p: p.name)
                 if args.replay else extract(connection, settings, args.end))
        for path in files:
            received, inserted = load_file(connection, path)
            stats["files_loaded"] += 1
            stats["rows_received"] += received
            stats["rows_inserted"] += inserted

        log.info("step 3/5 build silver")
        with connection.transaction():
            connection.execute(queries.INSERT_DIM_COUNTRY)
            connection.execute(queries.INSERT_FACT)

        log.info("step 4/5 quality checks")
        failed = []
        for name, sql in queries.QUALITY_CHECKS.items():
            bad_rows = connection.execute(sql).fetchone()[0]
            log.info("  %-48s %s", name, "ok" if bad_rows == 0 else f"FAILED ({bad_rows} rows)")
            if bad_rows:
                failed.append(name)
        if failed:
            raise RuntimeError(f"quality checks failed: {failed}")

        log.info("step 5/5 build gold")
        with connection.transaction():
            connection.execute(queries.CLEAR_GOLD)
            connection.execute(queries.BUILD_GOLD, {"completeness_target_pct": settings.completeness_target_pct})

        stats["status"] = "success"
        return 0
    except KeyboardInterrupt:
        stats["status"] = "interrupted"
        raise
    except Exception:
        log.exception("pipeline failed")
        return 1
    finally:
        connection.execute(queries.FINISH_RUN, stats)
        log.info("run finished: %s, %d files, %d rows received, %d inserted",
                 stats["status"], stats["files_loaded"], stats["rows_received"], stats["rows_inserted"])
        for table, count in connection.execute(queries.ROW_COUNTS).fetchall():
            log.info("  %-28s %d rows", table, count)
        connection.close()


if __name__ == "__main__":
    sys.exit(main())