import json
import sqlite3
import traceback
from pathlib import Path

from api.handlers import replace_ingestion_source
from api.rabbit import declare_ingest_queue, get_connection
from config import DATABASE
from config.settings import RAG_INGEST_QUEUE
from ingestion import extract_policy_pages
from ingestion.local_chunking import extract_pdf_pages_layout, cross_page_policy_chunks


def open_worker_db() -> sqlite3.Connection:
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def _normalize_chunks(chunks: list) -> list[tuple[int | None, str]]:
    normalized: list[tuple[int | None, str]] = []
    for chunk in chunks:
        if isinstance(chunk, dict):
            page = chunk.get("page_number", chunk.get("page"))
            text = str(chunk.get("text", ""))
            normalized.append((page, text))
        elif isinstance(chunk, (tuple, list)):
            if len(chunk) >= 3:
                page = chunk[1] if isinstance(chunk[1], (int, type(None))) else chunk[0]
                text = str(chunk[2])
                normalized.append((page, text))
            elif len(chunk) == 2:
                normalized.append((chunk[0], str(chunk[1])))
            elif len(chunk) == 1:
                normalized.append((None, str(chunk[0])))
            else:
                normalized.append((None, ""))
        else:
            normalized.append((None, str(chunk)))
    return normalized


def process_ingest_job(payload: dict) -> None:
    pdf_path = Path(payload["file_path"])
    raw_content = pdf_path.read_bytes()
    pages = extract_pdf_pages_layout(raw_content)
    chunks = cross_page_policy_chunks(pages)

    db = open_worker_db()
    try:
        replace_ingestion_source(
            db,
            payload["source_type"],
            payload["filename"],
            payload["uploaded_by"],
            [],
            chunks,
        )
    finally:
        db.close()

    pdf_path.unlink(missing_ok=True)


def run_worker() -> None:
    conn = get_connection()
    channel = conn.channel()
    declare_ingest_queue(channel)
    channel.basic_qos(prefetch_count=1)

    def on_message(ch, method, _properties, body):
        payload = json.loads(body.decode("utf-8"))
        filename = payload.get("filename")
        print(f"[worker] Indexing {filename}...")
        try:
            process_ingest_job(payload)
            ch.basic_ack(delivery_tag=method.delivery_tag)
            print(f"[worker] Finished {filename}")
        except Exception as exc:
            print(f"[worker] Error indexing {filename}: {exc}")
            traceback.print_exc()
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)

    channel.basic_consume(queue=RAG_INGEST_QUEUE, on_message_callback=on_message)
    print(f"[worker] Waiting for jobs on '{RAG_INGEST_QUEUE}'. Press Ctrl+C to stop.")
    channel.start_consuming()


if __name__ == "__main__":
    run_worker()