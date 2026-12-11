import io
import zipfile
import zlib
from xml.etree import ElementTree

from .errors import IngestionError


MAX_DOCX_XML_BYTES = 10 * 1024 * 1024
WORD_NAMESPACE = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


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
