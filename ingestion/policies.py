import io

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .errors import IngestionError


PDF_CHUNK_WORDS = 800
PDF_CHUNK_OVERLAP_WORDS = 100
MAX_PDF_PAGES = 500


def extract_policy_pages(raw_content):
    try:
        reader = PdfReader(io.BytesIO(raw_content), strict=True)
    except (PdfReadError, ValueError, OSError) as exc:
        raise IngestionError("The PDF could not be read. Check that it is a valid PDF.") from exc

    if reader.is_encrypted:
        raise IngestionError("Password-protected PDFs are not supported.")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise IngestionError(f"PDFs may contain at most {MAX_PDF_PAGES} pages.")
    if not reader.pages:
        raise IngestionError("The PDF contains no pages.")

    pages = []
    for page_number, page in enumerate(reader.pages, start=1):
        try:
            text = (page.extract_text() or "").strip()
        except (PdfReadError, ValueError, UnicodeError) as exc:
            raise IngestionError(f"Could not extract text from PDF page {page_number}.") from exc
        if not text:
            raise IngestionError(
                f"PDF page {page_number} has no selectable text. Scanned/image-only pages are not supported."
            )
        pages.append((page_number, text))
    return pages


def chunk_policy_pages(pages):
    chunks = []
    step = PDF_CHUNK_WORDS - PDF_CHUNK_OVERLAP_WORDS
    for page_number, text in pages:
        words = text.split()
        for start in range(0, len(words), step):
            chunk_words = words[start : start + PDF_CHUNK_WORDS]
            if not chunk_words:
                continue
            chunks.append((page_number, " ".join(chunk_words)))
            if start + PDF_CHUNK_WORDS >= len(words):
                break
    return chunks
