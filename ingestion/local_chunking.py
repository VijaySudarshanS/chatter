import re
import shutil
import sqlite3
from pathlib import Path
import io

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from config import GEMINI_API_KEY
from .vectors import embed_documents
from .errors import IngestionError


SUPPORTED_CHUNKING_STRATEGIES = {
    "recursive-overlap",
    "paragraph-aware",
    "heading-aware",
}


def extract_pdf_pages_layout(raw_content: bytes) -> list[tuple[int, str]]:
    try:
        reader = PdfReader(io.BytesIO(raw_content), strict=True)
    except (PdfReadError, ValueError, OSError):
        try:
            reader = PdfReader(io.BytesIO(raw_content), strict=False)
        except (PdfReadError, ValueError, OSError) as exc:
            raise IngestionError(
                "The PDF could not be read. Check that it is a valid PDF."
            ) from exc
    if reader.is_encrypted:
        raise IngestionError("Password-protected PDFs are not supported.")
    if len(reader.pages) > 500:
        raise IngestionError("PDFs may contain at most 500 pages.")

    pages = []
    for page_number, page in enumerate(reader.pages, start=1):
        try:
            try:
                raw_text = page.extract_text(extraction_mode="layout") or ""
            except TypeError:
                raw_text = page.extract_text() or ""
        except (PdfReadError, ValueError, UnicodeError) as exc:
            raise IngestionError(
                f"Could not extract text from PDF page {page_number}."
            ) from exc
        text = "\n".join(
            " ".join(line.split())
            for line in raw_text.splitlines()
            if line.strip()
        ).strip()
        if not text:
            raise IngestionError(
                f"PDF page {page_number} has no selectable text. "
                "Scanned/image-only pages are not supported."
            )
        pages.append((page_number, text))
    return pages


def cross_page_policy_chunks(
    pages: list[tuple[int, str]],
    *,
    carry_chars: int = 900,
    chunk_chars: int = 2400,
    overlap_chars: int = 300,
) -> list[tuple[int, str]]:
    chunks = []
    previous_tail = ""
    for page_number, text in pages:
        combined = f"{previous_tail}\n{text}".strip() if previous_tail else text
        page_chunks = heading_aware_chunks(
            combined,
            chunk_chars=chunk_chars,
            overlap_chars=overlap_chars,
        )
        if not page_chunks:
            continue
        for chunk in page_chunks:
            chunks.append((page_number, chunk))
        previous_tail = text[-carry_chars:].strip()
    return chunks


def _clean_text(text: str) -> str:
    return str(text or "").strip()


def recursive_overlap_chunks(
    text: str,
    *,
    chunk_chars: int = 800,
    overlap_chars: int = 100,
) -> list[str]:
    if chunk_chars <= 0:
        raise ValueError("chunk_chars must be greater than zero.")
    if overlap_chars < 0 or overlap_chars >= chunk_chars:
        raise ValueError("overlap_chars must be non-negative and less than chunk_chars.")

    text = str(text or "").strip()
    if not text:
        return []
    if len(text) <= chunk_chars:
        return [text]

    chunks = []
    start = 0
    separators = ("\n\n", "\n", ". ", " ")
    while start < len(text):
        end = min(start + chunk_chars, len(text))
        if end < len(text):
            for separator in separators:
                boundary = text.rfind(separator, start, end)
                if boundary > start:
                    end = boundary + len(separator)
                    break
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap_chars)
    return chunks


def paragraph_aware_chunks(
    text: str,
    *,
    chunk_chars: int = 800,
    overlap_chars: int = 100,
) -> list[str]:
    text = str(text or "").strip()
    if not text:
        return []
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks = []
    current = ""
    for paragraph in paragraphs:
        candidate = f"{current}\n\n{paragraph}".strip() if current else paragraph
        if len(candidate) <= chunk_chars:
            current = candidate
            continue
        if current:
            chunks.append(current)
        if len(paragraph) <= chunk_chars:
            current = paragraph
        else:
            chunks.extend(
                recursive_overlap_chunks(
                    paragraph,
                    chunk_chars=chunk_chars,
                    overlap_chars=overlap_chars,
                )
            )
            current = ""
    if current:
        chunks.append(current)
    return chunks


def heading_aware_chunks(
    text: str,
    *,
    chunk_chars: int = 800,
    overlap_chars: int = 100,
) -> list[str]:
    text = str(text or "").strip()
    if not text:
        return []

    heading_pattern = re.compile(
        r"(?m)(?=^#{1,6}\s+\S.*$|^[A-Z][A-Z0-9 /&-]{2,}:?$)"
    )
    sections = [part.strip() for part in heading_pattern.split(text) if part.strip()]
    chunks = []
    for section in sections:
        if len(section) <= chunk_chars:
            chunks.append(section)
        else:
            chunks.extend(
                recursive_overlap_chunks(
                    section,
                    chunk_chars=chunk_chars,
                    overlap_chars=overlap_chars,
                )
            )
    return chunks


def chunk_text(
    text: str,
    *,
    strategy: str = "recursive-overlap",
    chunk_chars: int = 800,
    overlap_chars: int = 100,
) -> list[str]:
    strategy = strategy.strip().lower()
    if strategy not in SUPPORTED_CHUNKING_STRATEGIES:
        raise ValueError(
            f"Unsupported local chunking strategy: {strategy}. "
            f"Choose one of {sorted(SUPPORTED_CHUNKING_STRATEGIES)}."
        )
    if strategy == "paragraph-aware":
        chunks = paragraph_aware_chunks(
            text,
            chunk_chars=chunk_chars,
            overlap_chars=overlap_chars,
        )
    elif strategy == "heading-aware":
        chunks = heading_aware_chunks(
            text,
            chunk_chars=chunk_chars,
            overlap_chars=overlap_chars,
        )
    else:
        chunks = recursive_overlap_chunks(
            text,
            chunk_chars=chunk_chars,
            overlap_chars=overlap_chars,
        )
    return [_clean_text(chunk) for chunk in chunks if _clean_text(chunk)]


def seed_disposable_database(
    source_database: str | Path,
    destination_database: str | Path,
    *,
    text: str,
    filename: str = "local-sample.txt",
    source_type: str = "policy_pdf",
    page_number: int | None = 1,
    strategy: str = "recursive-overlap",
    chunk_chars: int = 800,
    overlap_chars: int = 100,
) -> dict:
    source = Path(source_database).resolve()
    destination = Path(destination_database).resolve()
    if source == destination:
        raise ValueError("source_database and destination_database must be different.")
    if not source.is_file():
        raise FileNotFoundError(f"Source database does not exist: {source}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)

    chunks = chunk_text(
        text,
        strategy=strategy,
        chunk_chars=chunk_chars,
        overlap_chars=overlap_chars,
    )
    if not chunks:
        raise ValueError("Text produced no chunks.")

    vectors = embed_documents(chunks)
    if len(vectors) != len(chunks):
        raise RuntimeError("Embedding service returned an incomplete chunk index.")

    db = sqlite3.connect(destination)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS ingestion_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                filename TEXT NOT NULL,
                uploaded_by INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (source_type, filename)
            );
            CREATE TABLE IF NOT EXISTS vector_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL REFERENCES ingestion_sources(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                page_number INTEGER,
                text TEXT NOT NULL,
                vector BLOB NOT NULL,
                UNIQUE (source_id, chunk_index)
            );
            """
        )
        db.execute(
            "DELETE FROM ingestion_sources WHERE source_type = ? AND filename = ?",
            (source_type, filename),
        )
        cursor = db.execute(
            "INSERT INTO ingestion_sources (source_type, filename, uploaded_by) VALUES (?, ?, NULL)",
            (source_type, filename),
        )
        source_id = cursor.lastrowid
        db.executemany(
            """
            INSERT INTO vector_chunks
                (source_id, chunk_index, page_number, text, vector)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (source_id, index, page_number, chunk, vector)
                for index, (chunk, vector) in enumerate(zip(chunks, vectors))
            ],
        )
        db.commit()
    finally:
        db.close()

    return {
        "database": str(destination),
        "source_id": source_id,
        "chunk_ids": list(range(len(chunks))),
        "vector_dimensions": len(vectors[0]) // 4,
        "gemini_embeddings": bool(GEMINI_API_KEY),
        "strategy": strategy,
    }
