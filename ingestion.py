import csv
import hashlib
import io
import math
import re
import struct
import zipfile
import zlib
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from embeddings import gemini_api_key, gemini_embeddings
from pypdf import PdfReader
from pypdf.errors import PdfReadError


VECTOR_DIMENSIONS = 256
PDF_CHUNK_WORDS = 800
PDF_CHUNK_OVERLAP_WORDS = 100
MAX_PDF_PAGES = 500
MAX_CSV_ROWS = 5000
PRODUCT_COLUMNS = ("product_id", "name", "description", "category", "price", "stock")
MAX_DOCX_XML_BYTES = 10 * 1024 * 1024
WORD_NAMESPACE = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class IngestionError(ValueError):
    pass


def vector_tokens(text):
    return re.findall(r"[a-z0-9]+", text.casefold())


def extract_docx_text(raw_content):
    try:
        with zipfile.ZipFile(io.BytesIO(raw_content)) as archive:
            document_info = archive.getinfo("word/document.xml")
            if document_info.file_size > MAX_DOCX_XML_BYTES:
                raise IngestionError("The Word document contains too much text to process.")
            document_xml = archive.read(document_info)
        if b"<!DOCTYPE" in document_xml.upper() or b"<!ENTITY" in document_xml.upper():
            raise IngestionError("The Word document contains unsupported XML declarations.")
        root = ElementTree.fromstring(document_xml)
    except IngestionError:
        raise
    except (
        ElementTree.ParseError,
        KeyError,
        OSError,
        RuntimeError,
        NotImplementedError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        EOFError,
        zlib.error,
    ) as exc:
        raise IngestionError("The Word document could not be read. Check that it is a valid .docx file.") from exc

    paragraphs = []
    for paragraph in root.iter(f"{WORD_NAMESPACE}p"):
        parts = []
        for element in paragraph.iter():
            if element.tag == f"{WORD_NAMESPACE}t":
                parts.append(element.text or "")
            elif element.tag == f"{WORD_NAMESPACE}tab":
                parts.append("\t")
            elif element.tag in {f"{WORD_NAMESPACE}br", f"{WORD_NAMESPACE}cr"}:
                parts.append("\n")
        text = "".join(parts).strip()
        if text:
            paragraphs.append(text)
    content = "\n\n".join(paragraphs).strip()
    if not content:
        raise IngestionError("The Word document contains no readable text.")
    return content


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


def parse_product_csv(raw_content):
    try:
        text = raw_content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IngestionError("The CSV must be saved as UTF-8 text.") from exc

    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if not reader.fieldnames:
            raise IngestionError("The CSV must include a header row.")
        headers = [header.strip().lower() if header else "" for header in reader.fieldnames]
        if len(headers) != len(set(headers)):
            raise IngestionError("The CSV contains duplicate column names.")
        missing = [column for column in PRODUCT_COLUMNS if column not in headers]
        if missing:
            raise IngestionError(f"Missing required CSV columns: {', '.join(missing)}.")

        reader.fieldnames = headers
        products = []
        seen_ids = set()
        for row_number, row in enumerate(reader, start=2):
            if row_number - 1 > MAX_CSV_ROWS:
                raise IngestionError(f"CSV files may contain at most {MAX_CSV_ROWS} product rows.")
            if row is None:
                continue
            if None in row:
                extra_values = row.pop(None)
                if any(value.strip() for value in extra_values if value):
                    raise IngestionError(f"CSV row {row_number} has more fields than the header.")
            if all(value is None or not value.strip() for value in row.values()):
                continue

            product = {}
            for column in PRODUCT_COLUMNS:
                value = row.get(column)
                if value is None or not value.strip():
                    raise IngestionError(f"CSV row {row_number} is missing {column}.")
                product[column] = value.strip()
            field_limits = {"product_id": 128, "name": 500, "description": 10000, "category": 128}
            for column, maximum_length in field_limits.items():
                if len(product[column]) > maximum_length:
                    raise IngestionError(
                        f"CSV row {row_number} {column} must be {maximum_length} characters or fewer."
                    )

            normalized_id = product["product_id"].casefold()
            if normalized_id in seen_ids:
                raise IngestionError(f"CSV row {row_number} repeats product_id {product['product_id']}.")
            seen_ids.add(normalized_id)

            try:
                if len(product["price"]) > 12:
                    raise IngestionError(f"CSV row {row_number} price is too large.")
                price = Decimal(product["price"])
            except InvalidOperation as exc:
                raise IngestionError(f"CSV row {row_number} has an invalid price.") from exc
            if not price.is_finite() or price < 0 or price > Decimal("999999999.99"):
                raise IngestionError(f"CSV row {row_number} price must be between 0 and 999999999.99.")
            if price.as_tuple().exponent < -2:
                raise IngestionError(f"CSV row {row_number} price may have at most 2 decimal places.")

            if not re.fullmatch(r"[0-9]+", product["stock"]):
                raise IngestionError(f"CSV row {row_number} stock must be a non-negative whole number.")
            if len(product["stock"]) > 19:
                raise IngestionError(f"CSV row {row_number} stock is too large.")
            stock = int(product["stock"])
            if stock > 9223372036854775807:
                raise IngestionError(f"CSV row {row_number} stock is too large.")

            product["price"] = format(price, ".2f")
            product["stock"] = stock
            products.append(product)
    except csv.Error as exc:
        raise IngestionError(f"The CSV could not be parsed: {exc}") from exc

    if not products:
        raise IngestionError("The CSV contains no product rows.")
    return products


def product_text(product):
    return "\n".join(
        (
            f"Product ID: {product['product_id']}",
            f"Name: {product['name']}",
            f"Description: {product['description']}",
            f"Category: {product['category']}",
            f"Price: {product['price']}",
            f"Stock: {product['stock']}",
        )
    )


def vectorize_text(text):
    """Create a deterministic, normalized lexical feature vector without model downloads."""
    words = vector_tokens(text)
    features = list(words)
    features.extend(f"{left} {right}" for left, right in zip(words, words[1:]))
    vector = [0.0] * VECTOR_DIMENSIONS
    for feature in features:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "little")
        index = value % VECTOR_DIMENSIONS
        vector[index] += 1.0 if value & (1 << 63) else -1.0
    norm = math.sqrt(sum(component * component for component in vector))
    if norm:
        vector = [component / norm for component in vector]
    return struct.pack(f"<{VECTOR_DIMENSIONS}f", *vector)


def embed_documents(texts):
    if gemini_api_key():
        return gemini_embeddings(texts, "RETRIEVAL_DOCUMENT")
    return [vectorize_text(text) for text in texts]


def embed_query(text):
    if gemini_api_key():
        return gemini_embeddings([text], "RETRIEVAL_QUERY")[0]
    return vectorize_text(text)


def cosine_similarity(left_vector, right_vector):
    try:
        if (
            len(left_vector) == 0
            or len(left_vector) != len(right_vector)
            or len(left_vector) % 4
        ):
            raise ValueError("Stored vectors do not match the configured vector dimensions.")
        dimensions = len(left_vector) // 4
        left = struct.unpack(f"<{dimensions}f", left_vector)
        right = struct.unpack(f"<{dimensions}f", right_vector)
    except (struct.error, TypeError) as exc:
        raise ValueError("Stored vector data is malformed.") from exc
    return max(-1.0, min(1.0, sum(a * b for a, b in zip(left, right))))
