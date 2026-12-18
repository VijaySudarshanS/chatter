import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app, jsonify, request, session
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

from config import ALLOWED_DOCUMENT_EXTENSIONS, MAX_DOCUMENT_BYTES, RABBITMQ_URL
from ingestion import (
    EmbeddingError,
    IngestionError,
    chunk_policy_pages,
    embed_documents,
    extract_docx_text,
    extract_policy_pages,
    parse_product_csv,
    product_text,
)
from ingestion.local_chunking import extract_pdf_pages_layout, cross_page_policy_chunks
from retrieval import citation_for, retrieve_context, retrieval_query_error

from .errors import unavailable_response
from api.rabbit import publish_ingest_job


def _get_db():
    from app import get_db

    return get_db()


def _replace_ingestion_source(*args):
    from app import replace_ingestion_source

    return replace_ingestion_source(*args)


def list_conversations():
    rows = _get_db().execute(
        """
        SELECT id, title, updated_at FROM conversations
        WHERE user_id = ? ORDER BY updated_at DESC, id DESC
        """,
        (session["user_id"],),
    ).fetchall()
    return jsonify(conversations=[dict(row) for row in rows])


def get_conversation(conversation_id):
    db = _get_db()
    conversation = db.execute(
        "SELECT id FROM conversations WHERE id = ? AND user_id = ?",
        (conversation_id, session["user_id"]),
    ).fetchone()
    if conversation is None:
        return jsonify(error="Conversation not found."), 404
    messages = db.execute(
        "SELECT role, content, created_at FROM messages WHERE conversation_id = ? ORDER BY id",
        (conversation_id,),
    ).fetchall()
    return jsonify(messages=[dict(row) for row in messages])


def delete_conversation(conversation_id):
    try:
        db = _get_db()
        with db:
            deleted = db.execute(
                "DELETE FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, session["user_id"]),
            )
            if deleted.rowcount != 1:
                current_app.logger.warning(
                    "Conversation deletion not found: conversation_id=%s user_id=%s",
                    conversation_id,
                    session["user_id"],
                )
                return jsonify(error="Conversation not found."), 404
    except sqlite3.Error as exc:
        current_app.logger.exception(
            "Conversation deletion failed (conversation_id=%s user_id=%s)",
            conversation_id,
            session["user_id"],
        )
        return jsonify(error=f"Conversation deletion failed: {exc}"), 503
    return jsonify(message="Conversation deleted.", conversation_id=conversation_id)


def list_knowledge_sources():
    try:
        rows = _get_db().execute(
            """
            SELECT id, source_type, filename AS title, created_at,
                   CASE
                       WHEN source_type = 'policy_pdf' THEN (
                           SELECT COUNT(DISTINCT page_number)
                           FROM vector_chunks WHERE source_id = ingestion_sources.id
                       )
                       ELSE (
                           SELECT COUNT(*) FROM products
                           WHERE source_id = ingestion_sources.id
                       )
                   END AS item_count,
                   (
                       SELECT COUNT(*) FROM vector_chunks
                       WHERE source_id = ingestion_sources.id
                   ) AS chunk_count
            FROM ingestion_sources
            UNION ALL
            SELECT id, 'text_document', title, created_at, 1, 0
            FROM documents
            ORDER BY created_at DESC, title COLLATE NOCASE
            """
        ).fetchall()
    except sqlite3.Error:
        return unavailable_response(
            "The shared source list is temporarily unavailable. Please try again.",
            "Shared source listing failed",
        )
    return jsonify(sources=[dict(row) for row in rows])


def delete_knowledge_source(source_type, source_id):
    try:
        db = _get_db()
        with db:
            if source_type == "text_document":
                deleted = db.execute(
                    "DELETE FROM documents WHERE id = ?",
                    (source_id,),
                )
            elif source_type in {"policy_pdf", "product_csv"}:
                deleted = db.execute(
                    "DELETE FROM ingestion_sources WHERE id = ? AND source_type = ?",
                    (source_id, source_type),
                )
            else:
                current_app.logger.warning(
                    "Knowledge source deletion not found: source_type=%s source_id=%s user_id=%s",
                    source_type,
                    source_id,
                    session["user_id"],
                )
                return jsonify(error="Knowledge source not found."), 404
            if deleted.rowcount != 1:
                current_app.logger.warning(
                    "Knowledge source deletion not found: source_type=%s source_id=%s user_id=%s",
                    source_type,
                    source_id,
                    session["user_id"],
                )
                return jsonify(error="Knowledge source not found."), 404
    except sqlite3.Error as exc:
        current_app.logger.exception(
            "Knowledge source deletion failed (source_type=%s source_id=%s user_id=%s)",
            source_type,
            source_id,
            session["user_id"],
        )
        return jsonify(error=f"Knowledge source deletion failed: {exc}"), 503
    return jsonify(message="Knowledge source deleted.", source_id=source_id)


def send_message():
    payload = request.get_json(silent=True) or {}
    question = payload.get("message", "")
    if not isinstance(question, str) or not question.strip():
        return jsonify(error="Type a question before sending."), 400
    question = question.strip()
    if len(question) > 2000:
        return jsonify(error="Keep your question under 2,000 characters."), 400
    query_error = retrieval_query_error(question)
    if query_error:
        return jsonify(error=query_error), 400

    try:
        db = _get_db()
        conversation_id = payload.get("conversation_id")
        if conversation_id is not None:
            try:
                conversation_id = int(conversation_id)
            except (TypeError, ValueError):
                return jsonify(error="That conversation could not be found."), 400
            conversation = db.execute(
                "SELECT id FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, session["user_id"]),
            ).fetchone()
            if conversation is None:
                return jsonify(error="That conversation could not be found."), 404
        else:
            conversation_id = None
            title = question[:60] + ("..." if len(question) > 60 else "")
    except sqlite3.Error:
        return unavailable_response(
            "Chat history is temporarily unavailable. Please try again.",
            "Chat conversation lookup failed",
        )

    try:
        results = retrieve_context(question, limit=3)
    except (sqlite3.Error, ValueError):
        return unavailable_response(
            "Knowledge search is temporarily unavailable. Please try again.",
            "Chat knowledge retrieval failed",
        )
    if results:
        excerpts = [
            f"“{match['snippet']}”\nSource: {citation_for(match)}"
            for match in results
        ]
        if len(results) == 1:
            response = "Here is the best-supported excerpt from one indexed source:\n\n"
        else:
            response = "Here are excerpts from the distinct sources you asked me to compare:\n\n"
        response += "\n\n".join(excerpts)
    else:
        response = (
            "I couldn’t find supporting information in the indexed policies, product catalog, "
            "or text documents. Try different terms or ask your HR or IT team to add the source."
        )

    try:
        with db:
            if conversation_id is None:
                cursor = db.execute(
                    "INSERT INTO conversations (user_id, title) VALUES (?, ?)",
                    (session["user_id"], title),
                )
                conversation_id = cursor.lastrowid
            db.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', ?)",
                (conversation_id, question),
            )
            db.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'assistant', ?)",
                (conversation_id, response),
            )
            db.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ? AND user_id = ?",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), conversation_id, session["user_id"]),
            )
    except sqlite3.Error:
        return unavailable_response(
            "Your chat reply could not be saved. Please try again.",
            "Chat message persistence failed",
        )
    return jsonify(
        conversation_id=conversation_id,
        user_message=question,
        answer=response,
        sources=[
            {
                "title": item["title"],
                "snippet": item["snippet"],
                "source_type": item["source_type"],
                "citation": citation_for(item),
                "page_number": item["page_number"],
                "product_id": item["product_id"],
                "similarity": round(item["similarity"], 4) if item["similarity"] is not None else None,
                "exact_match": item["exact_match"],
            }
            for item in results
        ],
    )


def search():
    query = request.args.get("q", "").strip()
    if len(query) > 200:
        return jsonify(error="Keep your search under 200 characters."), 400
    query_error = retrieval_query_error(query)
    if query_error:
        return jsonify(error=query_error), 400
    try:
        results = retrieve_context(query, limit=8)
    except (sqlite3.Error, ValueError):
        return unavailable_response(
            "Knowledge search is temporarily unavailable. Please try again.",
            "Document search retrieval failed",
        )
    return jsonify(results=results)


def upload_document():
    uploaded_file = request.files.get("document")
    if uploaded_file is None or not uploaded_file.filename:
        return jsonify(error="Choose a .txt, .md, or .docx file to upload."), 400
    filename = secure_filename(uploaded_file.filename)
    if Path(filename).suffix.lower() not in ALLOWED_DOCUMENT_EXTENSIONS:
        return jsonify(error="Only .txt, .md, and .docx documents are supported."), 400
    try:
        raw_content = uploaded_file.stream.read(MAX_DOCUMENT_BYTES + 1)
    finally:
        uploaded_file.close()
    if len(raw_content) > MAX_DOCUMENT_BYTES:
        return jsonify(error="Documents must be 2 MB or smaller."), 413
    if Path(filename).suffix.lower() == ".docx":
        try:
            content = extract_docx_text(raw_content)
        except IngestionError as exc:
            return jsonify(error=str(exc)), 400
    else:
        try:
            content = raw_content.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            return jsonify(error="The document must be saved as UTF-8 text."), 400
    if not content:
        return jsonify(error="That document is empty."), 400

    try:
        db = _get_db()
        with db:
            db.execute(
                "INSERT INTO documents (title, content, uploaded_by) VALUES (?, ?, ?)",
                (filename, content, session["user_id"]),
            )
    except sqlite3.Error:
        return unavailable_response(
            "The document could not be saved. No changes were made; please try again.",
            "Text document persistence failed",
        )
    return jsonify(message=f"{filename} is ready to search.", title=filename), 201


def read_ingestion_upload(expected_extension):
    uploaded_file = request.files.get("document")
    if uploaded_file is None or not uploaded_file.filename:
        raise IngestionError(f"Choose a {expected_extension} file to upload.")
    filename = secure_filename(uploaded_file.filename)
    if not filename or Path(filename).suffix.lower() != expected_extension:
        raise IngestionError(f"Only {expected_extension} files are supported for this import.")
    try:
        raw_content = uploaded_file.stream.read(MAX_DOCUMENT_BYTES + 1)
    finally:
        uploaded_file.close()
    if len(raw_content) > MAX_DOCUMENT_BYTES:
        raise RequestEntityTooLarge()
    if not raw_content:
        raise IngestionError("The uploaded file is empty.")
    return filename, raw_content


def replace_ingestion_source(db, source_type, filename, uploaded_by, products, chunks):
    normalized_chunks = []
    for chunk in chunks:
        if isinstance(chunk, dict):
            normalized_chunks.append(
                (chunk.get("page_number", chunk.get("page")), str(chunk.get("text", "")))
            )
        elif isinstance(chunk, (tuple, list)):
            if len(chunk) >= 3:
                normalized_chunks.append((chunk[1], str(chunk[2])))
            elif len(chunk) == 2:
                normalized_chunks.append((chunk[0], str(chunk[1])))
            elif len(chunk) == 1:
                normalized_chunks.append((None, str(chunk[0])))
            else:
                normalized_chunks.append((None, ""))
        else:
            normalized_chunks.append((None, str(chunk)))

    chunk_vectors = embed_documents([text for _page, text in normalized_chunks])
    if len(chunk_vectors) != len(normalized_chunks):
        raise EmbeddingError("Embedding service returned an incomplete document index.")
    with db:
        db.execute(
            "DELETE FROM ingestion_sources WHERE source_type = ? AND filename = ?",
            (source_type, filename),
        )
        cursor = db.execute(
            """
            INSERT INTO ingestion_sources (source_type, filename, uploaded_by)
            VALUES (?, ?, ?)
            """,
            (source_type, filename, uploaded_by),
        )
        source_id = cursor.lastrowid
        if products:
            db.executemany(
                """
                INSERT INTO products
                    (source_id, row_number, product_id, name, description, category, price, stock)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        source_id,
                        row_number,
                        product["product_id"],
                        product["name"],
                        product["description"],
                        product["category"],
                        product["price"],
                        product["stock"],
                    )
                    for row_number, product in enumerate(products, start=2)
                ],
            )
        if normalized_chunks:
            db.executemany(
                """
                INSERT INTO vector_chunks
                    (source_id, chunk_index, page_number, text, vector)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (source_id, index, page_number, text, vector)
                    for index, ((page_number, text), vector) in enumerate(
                        zip(normalized_chunks, chunk_vectors)
                    )
                ],
            )
    return source_id


def ingest_policy_pdf():
    try:
        filename, raw_content = read_ingestion_upload(".pdf")
        pages = extract_pdf_pages_layout(raw_content)
    except IngestionError as exc:
        return jsonify(error=str(exc)), 400

    chunks = cross_page_policy_chunks(pages)
    if not RABBITMQ_URL:
        try:
            source_id = _replace_ingestion_source(
                _get_db(),
                "policy_pdf",
                filename,
                session["user_id"],
                [],
                chunks,
            )
        except EmbeddingError:
            return unavailable_response(
                "The PDF could not be indexed right now. No changes were made; please try again.",
                "Policy PDF embedding generation failed",
            )
        except sqlite3.Error:
            return unavailable_response(
                "The PDF could not be saved. No changes were made; please try again.",
                "Policy PDF ingestion persistence failed",
            )
        return jsonify(
            message=f"Imported {filename} ({len(pages)} page(s)) and stored {len(chunks)} vector(s).",
            status="indexed",
            filename=filename,
            source_id=source_id,
            pages=len(pages),
            chunks=len(chunks),
        ), 201

    upload_dir = Path("instance") / "pending_pdfs"
    upload_dir.mkdir(parents=True, exist_ok=True)
    pending_path = upload_dir / filename
    pending_path.write_bytes(raw_content)

    try:
        publish_ingest_job(
            {
                "source_type": "policy_pdf",
                "filename": filename,
                "file_path": str(pending_path),
                "uploaded_by": session["user_id"],
                "pages": len(pages),
            }
        )
    except Exception:
        current_app.logger.warning(
            "PDF queue publish failed; attempting synchronous indexing",
        )
        try:
            source_id = _replace_ingestion_source(
                _get_db(),
                "policy_pdf",
                filename,
                session["user_id"],
                [],
                chunks,
            )
        except EmbeddingError:
            return unavailable_response(
                "The PDF could not be indexed right now. No changes were made; please try again.",
                "Policy PDF embedding generation failed",
            )
        except sqlite3.Error:
            return unavailable_response(
                "The PDF could not be saved. No changes were made; please try again.",
                "Policy PDF ingestion persistence failed",
            )
        pending_path.unlink(missing_ok=True)
        return jsonify(
            message=f"Imported {filename} ({len(pages)} page(s)) and stored {len(chunks)} vector(s).",
            status="indexed",
            filename=filename,
            source_id=source_id,
            pages=len(pages),
            chunks=len(chunks),
        ), 201

    return jsonify(
        message=f"Queued {filename} ({len(pages)} page(s)) for background indexing.",
        status="queued",
        filename=filename,
        pages=len(pages),
    ), 202


def ingest_product_csv():
    try:
        filename, raw_content = read_ingestion_upload(".csv")
        products = parse_product_csv(raw_content)
    except IngestionError as exc:
        return jsonify(error=str(exc)), 400
    chunks = [(None, product_text(product)) for product in products]
    try:
        source_id = _replace_ingestion_source(
            _get_db(), "product_csv", filename, session["user_id"], products, chunks
        )
    except EmbeddingError:
        return unavailable_response(
            "The product CSV could not be indexed right now. No changes were made; please try again.",
            "Product CSV embedding generation failed",
        )
    except sqlite3.Error:
        return unavailable_response(
            "The product CSV could not be saved. No changes were made; please try again.",
            "Product CSV ingestion persistence failed",
        )
    return jsonify(
        message=f"Imported {len(products)} product(s) and stored {len(chunks)} vector(s).",
        source_id=source_id,
        products=len(products),
        chunks=len(chunks),
    ), 201


def request_entity_too_large(_error):
    if request.path.startswith("/api/"):
        return jsonify(error="Documents must be 2 MB or smaller."), 413
    return "Upload too large. Documents must be 2 MB or smaller.", 413