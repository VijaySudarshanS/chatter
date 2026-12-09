from bisect import bisect_left
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import smtplib
import sqlite3
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from embeddings import (
    GEMINI_EMBEDDING_BYTES,
    EmbeddingError,
    gemini_api_key,
    gemini_embeddings,
)
from ingestion import (
    IngestionError,
    chunk_policy_pages,
    cosine_similarity,
    embed_documents,
    extract_docx_text,
    extract_policy_pages,
    parse_product_csv,
    product_text,
    vectorize_text,
    vector_tokens,
)


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DATABASE = Path(
    os.environ.get("DATABASE_PATH", BASE_DIR / "instance" / "employee_assistant.sqlite3")
).resolve()
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_DOCUMENT_BYTES + 64 * 1024
VECTOR_SIMILARITY_THRESHOLD = 0.10
GEMINI_SIMILARITY_THRESHOLD = 0.30
RETRIEVAL_STOPWORDS = frozenset(
    """
    a about above after again all am an and any are around as at be because been before
    being below between both but by can could did do does doing down during each either
    few for from further had has have having he her here hers herself him himself his
    how i if in into is it its itself just least less many may me might mine more most
    much must my myself neither nor of on once only or other ought our ours ourselves
    out over own same she should so some such than that the their theirs them themselves
    then there these they this those through to too under until up very was we were what
    when where which while who whom why will with would you your yours yourself yourselves
    please tell show give explain describe find search look help need want
    """.split()
)
MULTI_SOURCE_REQUEST_RE = re.compile(
    r"\b(?:compare|comparison|contrast|versus|vs\.?)\b"
    r"|\b(?:multiple|several|both|all|different|two|three)\b.{0,32}"
    r"\b(?:sources?|documents?|docs?|files?|policies?)\b"
    r"|\bmore than one\b.{0,32}\b(?:sources?|documents?|docs?|files?|policies?)\b"
    r"|\b(?:across|between)\b.{0,48}\b(?:sources?|documents?|docs?|files?|policies?)\b",
    re.IGNORECASE,
)
ALLOWED_DOCUMENT_EXTENSIONS = {".docx", ".md", ".txt"}

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=MAX_REQUEST_BYTES,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() == "true",
    DEMO_MODE=os.environ.get("DEMO_MODE", "").lower() == "true",
    LOCAL_AUTH_DISABLED=os.environ.get("LOCAL_AUTH_DISABLED", "").lower() == "true",
    PASSWORD_RESET_TOKEN_TTL_SECONDS=1800,
    PASSWORD_RESET_DEV_MODE=os.environ.get("PASSWORD_RESET_DEV_MODE", "").lower() == "true",
    PUBLIC_BASE_URL=os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:5000").rstrip("/"),
    SMTP_HOST=os.environ.get("SMTP_HOST", ""),
    SMTP_PORT=int(os.environ.get("SMTP_PORT", "587")),
    SMTP_USE_TLS=os.environ.get("SMTP_USE_TLS", "true").lower() == "true",
    SMTP_USERNAME=os.environ.get("SMTP_USERNAME", ""),
    SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD", ""),
    SMTP_FROM=os.environ.get("SMTP_FROM", ""),
)


def get_db():
    if "db" not in g:
        DATABASE.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS password_reset_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at INTEGER NOT NULL,
            created_epoch INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            content TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS ingestion_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL CHECK (source_type IN ('policy_pdf', 'product_csv')),
            filename TEXT NOT NULL,
            uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (source_type, filename)
        );
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER NOT NULL REFERENCES ingestion_sources(id) ON DELETE CASCADE,
            row_number INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL,
            price TEXT NOT NULL,
            stock INTEGER NOT NULL CHECK (stock >= 0),
            UNIQUE (source_id, row_number)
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
        CREATE INDEX IF NOT EXISTS idx_conversations_user_updated
            ON conversations(user_id, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_password_reset_user_created
            ON password_reset_tokens(user_id, created_epoch DESC);
        CREATE INDEX IF NOT EXISTS idx_messages_conversation
            ON messages(conversation_id, id);
        CREATE INDEX IF NOT EXISTS idx_ingestion_sources_type
            ON ingestion_sources(source_type);
        CREATE INDEX IF NOT EXISTS idx_products_source
            ON products(source_id);
        CREATE INDEX IF NOT EXISTS idx_vector_chunks_source
            ON vector_chunks(source_id, chunk_index);
        """
    )
    db.commit()


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


@app.before_request
def protect_state_changing_requests():
    csrf_token()
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        if not hmac.compare_digest(session["csrf_token"], supplied):
            app.logger.warning(
                "CSRF validation failed: method=%s path=%s",
                request.method,
                request.path,
            )
            if request.path.startswith("/api/") or request.is_json:
                return jsonify(error="Your session expired. Refresh and try again."), 400
            abort(400, description="Invalid form token. Refresh the page and try again.")


def local_auth_bypass_enabled():
    if not app.config["LOCAL_AUTH_DISABLED"] or app.config["DEMO_MODE"]:
        return False
    try:
        request_host = urlsplit(f"//{request.host}").hostname
        remote_is_loopback = ipaddress.ip_address(request.remote_addr).is_loopback
    except (TypeError, ValueError):
        return False
    return request_host in {"localhost", "127.0.0.1", "::1"} and remote_is_loopback


@app.before_request
def configure_local_development_session():
    if session.get("local_auth") and not local_auth_bypass_enabled():
        session.clear()
        csrf_token()

    if not local_auth_bypass_enabled():
        return None

    try:
        db = get_db()
        user = db.execute(
            "SELECT id, name, email FROM users WHERE email = ?",
            ("local-development@localhost.invalid",),
        ).fetchone()
        if user is None:
            with db:
                db.execute(
                    """
                    INSERT OR IGNORE INTO users (name, email, password_hash)
                    VALUES (?, ?, ?)
                    """,
                    (
                        "Local user",
                        "local-development@localhost.invalid",
                        generate_password_hash(secrets.token_urlsafe(32)),
                    ),
                )
            user = db.execute(
                "SELECT id, name, email FROM users WHERE email = ?",
                ("local-development@localhost.invalid",),
            ).fetchone()
        if user is None:
            raise sqlite3.IntegrityError("Local development user could not be initialized.")
    except sqlite3.Error:
        app.logger.exception("Local development session initialization failed")
        return jsonify(error="The local session could not be started. Please try again."), 503

    session.update(
        local_auth=True,
        user_id=user["id"],
        user_name=user["name"],
        user_email=user["email"],
    )
    return None


@app.context_processor
def inject_local_auth_state():
    return {"local_auth_disabled": local_auth_bypass_enabled()}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith("/api/"):
                if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
                    app.logger.warning(
                        "Unauthenticated API mutation rejected: method=%s path=%s",
                        request.method,
                        request.path,
                    )
                return jsonify(error="Please sign in to continue."), 401
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def tokenize(text):
    return re.findall(r"[a-z0-9][a-z0-9'-]*", text.lower())


def retrieval_terms(text):
    return [term for term in vector_tokens(text) if term not in RETRIEVAL_STOPWORDS]


def minimum_term_overlap(query_term_count):
    if query_term_count <= 1:
        return 1
    return max(2, (query_term_count + 3) // 4)


def retrieval_snippet(text, query, max_chars=700):
    content = re.sub(r"\s+", " ", text).strip()
    if len(content) <= max_chars:
        return content

    terms = set(retrieval_terms(query))
    if not terms:
        return content[:max_chars].rstrip() + "..."

    positions = [
        (match.start(), match.group())
        for match in re.finditer(r"[a-z0-9]+", content.casefold())
        if match.group() in terms
    ]
    if not positions:
        return content[:max_chars].rstrip() + "..."

    starts = sorted(
        {
            max(0, position - max_chars // 3)
            for position, _term in positions
        }
    )
    position_offsets = [position for position, _term in positions]
    best_start = starts[0]
    best_score = (-1, -1, 0)
    for start in starts:
        first = bisect_left(position_offsets, start)
        last = bisect_left(position_offsets, start + max_chars)
        window_positions = positions[first:last]
        score = (
            len({term for _position, term in window_positions}),
            len(window_positions),
            -start,
        )
        if score > best_score:
            best_score = score
            best_start = start

    if best_start:
        boundary = content.find(" ", best_start)
        if boundary != -1:
            best_start = boundary + 1
    end = min(len(content), best_start + max_chars)
    if end < len(content):
        boundary = content.rfind(" ", best_start, end)
        if boundary > best_start:
            end = boundary
    return (
        ("..." if best_start else "")
        + content[best_start:end].strip()
        + ("..." if end < len(content) else "")
    )


def document_sections(content):
    sections = []
    for paragraph in re.split(r"\n\s*\n", content.strip()):
        paragraph = re.sub(r"\s+", " ", paragraph).strip()
        if not paragraph:
            continue
        while len(paragraph) > 900:
            split_at = paragraph.rfind(" ", 0, 900)
            if split_at < 1:
                split_at = 900
            sections.append(paragraph[:split_at].strip())
            paragraph = paragraph[split_at:].strip()
        sections.append(paragraph)
    return sections


def search_documents(query, limit=None):
    terms = set(retrieval_terms(query))
    if not terms:
        return []

    minimum_overlap = minimum_term_overlap(len(terms))
    rows = get_db().execute("SELECT id, title, content FROM documents").fetchall()
    matches = []
    for document in rows:
        for section in document_sections(document["content"]):
            words = vector_tokens(section)
            word_set = set(words)
            overlap = terms & word_set
            if len(overlap) < minimum_overlap:
                continue
            score = len(overlap) / len(terms) + min(
                sum(words.count(term) for term in overlap), 5
            ) * 0.02
            if query.strip().lower() in section.lower():
                score += 1
            matches.append(
                {
                    "id": document["id"],
                    "title": document["title"],
                    "snippet": retrieval_snippet(section, query),
                    "score": score,
                }
            )
    matches.sort(key=lambda result: result["score"], reverse=True)
    unique_matches = []
    seen_documents = set()
    for match in matches:
        if match["id"] in seen_documents:
            continue
        seen_documents.add(match["id"])
        unique_matches.append(match)
        if limit is not None and len(unique_matches) >= limit:
            break
    return unique_matches


def product_id_from_chunk(text):
    first_line = text.splitlines()[0] if text else ""
    prefix = "Product ID: "
    if first_line.startswith(prefix):
        return first_line[len(prefix) :].strip()
    return None


def product_id_matches_query(product_id, query):
    if not product_id:
        return False
    parts = re.findall(r"[A-Za-z0-9]+", product_id)
    if not parts:
        return False
    identifier_pattern = r"[\W_]*".join(re.escape(part) for part in parts)
    pattern = rf"(?<![A-Za-z0-9]){identifier_pattern}(?![A-Za-z0-9])"
    return re.search(pattern, query, flags=re.IGNORECASE) is not None


def search_vector_chunks(query, limit=None):
    query_vector = vectorize_text(query)
    query_terms = set(retrieval_terms(query))
    minimum_overlap = minimum_term_overlap(len(query_terms)) if query_terms else 1

    rows = get_db().execute(
        """
        SELECT v.source_id, v.chunk_index, v.page_number, v.text, v.vector,
               s.source_type, s.filename
        FROM vector_chunks AS v
        JOIN ingestion_sources AS s ON s.id = v.source_id
        ORDER BY v.source_id, v.chunk_index
        """
    ).fetchall()
    has_gemini_vectors = any(
        len(row["vector"]) == GEMINI_EMBEDDING_BYTES for row in rows
    )
    gemini_query_vector = None
    if has_gemini_vectors:
        if not gemini_api_key():
            raise EmbeddingError(
                "GEMINI_API_KEY is required to search Gemini-indexed documents."
            )
        gemini_query_vector = gemini_embeddings([query], "RETRIEVAL_QUERY")[0]

    matches = []
    for row in rows:
        is_gemini_vector = len(row["vector"]) == GEMINI_EMBEDDING_BYTES
        if is_gemini_vector:
            similarity = cosine_similarity(gemini_query_vector, row["vector"])
        else:
            if not query_terms or not any(query_vector):
                continue
            similarity = cosine_similarity(query_vector, row["vector"])
        product_id = product_id_from_chunk(row["text"]) if row["source_type"] == "product_csv" else None
        exact_match = product_id_matches_query(product_id, query)
        document_terms = set(retrieval_terms(row["text"]))
        overlap = query_terms.intersection(document_terms)
        complete_lexical_match = query_terms.issubset(document_terms)
        if not exact_match:
            if is_gemini_vector:
                if similarity < GEMINI_SIMILARITY_THRESHOLD:
                    continue
            elif (
                len(overlap) < minimum_overlap
                or (
                    similarity < VECTOR_SIMILARITY_THRESHOLD
                    and not complete_lexical_match
                )
            ):
                continue
        matches.append(
            {
                "id": f"{row['source_type']}:{row['source_id']}:{row['chunk_index']}",
                "source_id": row["source_id"],
                "source_type": row["source_type"],
                "title": row["filename"],
                "snippet": retrieval_snippet(row["text"], query),
                "score": (
                    1.0
                    if exact_match
                    else (
                        similarity
                        if is_gemini_vector
                        else max(similarity, len(overlap) / len(query_terms))
                    )
                ),
                "similarity": similarity,
                "exact_match": exact_match,
                "page_number": row["page_number"],
                "product_id": product_id,
            }
        )

    matches.sort(
        key=lambda item: (
            not item["exact_match"],
            -item["score"],
            item["title"].casefold(),
            item["page_number"] or 0,
            (item["product_id"] or "").casefold(),
        )
    )
    unique_matches = []
    seen = set()
    for match in matches:
        if match["source_type"] == "policy_pdf":
            key = (match["source_type"], match["source_id"], match["page_number"])
        else:
            key = (match["source_type"], match["source_id"], (match["product_id"] or "").casefold())
        if key in seen:
            continue
        seen.add(key)
        unique_matches.append(match)
        if limit is not None and len(unique_matches) >= limit:
            break
    return unique_matches


def requests_multiple_sources(query):
    return MULTI_SOURCE_REQUEST_RE.search(query) is not None


def retrieve_context(query, limit=3):
    vector_matches = search_vector_chunks(query)
    text_matches = []
    for match in search_documents(query):
        text_matches.append(
            {
                "id": f"text:{match['id']}",
                "source_id": match["id"],
                "source_type": "text_document",
                "title": match["title"],
                "snippet": match["snippet"],
                "score": min(match["score"], 1.0),
                "similarity": None,
                "exact_match": False,
                "page_number": None,
                "product_id": None,
            }
        )

    results = vector_matches + text_matches
    results.sort(
        key=lambda item: (
            not item["exact_match"],
            -item["score"],
            item["title"].casefold(),
            item["page_number"] or 0,
        )
    )
    if requests_multiple_sources(query):
        source_matches = []
        seen_sources = set()
        for match in results:
            source_key = (match["source_type"], match["source_id"])
            if source_key in seen_sources:
                continue
            seen_sources.add(source_key)
            source_matches.append(match)
            if len(source_matches) >= limit:
                break
        results = source_matches
    else:
        results = results[:1]
    for match in results:
        match["citation"] = citation_for(match)
    return results


def citation_for(match):
    if match["source_type"] == "policy_pdf":
        return f"{match['title']}, page {match['page_number']}"
    if match["source_type"] == "product_csv":
        return f"{match['title']}, product ID {match['product_id']}"
    return match["title"]


def unavailable_response(message, log_message, *log_args):
    app.logger.exception(log_message, *log_args)
    return jsonify(error=message), 503


def retrieval_query_error(query):
    terms = tokenize(query)
    if len("".join(terms)) < 2:
        return "Enter at least two searchable letters or numbers."
    return None


def current_user():
    return {
        "id": session["user_id"],
        "name": session["user_name"],
        "email": session["user_email"],
    }


def password_reset_email_configured():
    has_credentials = bool(app.config["SMTP_USERNAME"]) == bool(app.config["SMTP_PASSWORD"])
    return (
        bool(app.config["SMTP_HOST"])
        and bool(app.config["SMTP_FROM"])
        and 1 <= app.config["SMTP_PORT"] <= 65535
        and has_credentials
    )


def local_password_reset_fallback_enabled():
    if app.config["DEMO_MODE"] and not app.config["TESTING"]:
        return False
    if not (app.config["TESTING"] or app.config["PASSWORD_RESET_DEV_MODE"]):
        return False
    try:
        public_url = urlsplit(app.config["PUBLIC_BASE_URL"])
        request_host = urlsplit(f"//{request.host}").hostname
        remote_is_loopback = ipaddress.ip_address(request.remote_addr).is_loopback
    except (TypeError, ValueError):
        return False
    return (
        public_url.scheme in {"http", "https"}
        and public_url.hostname in {"localhost", "127.0.0.1", "::1"}
        and request_host in {"localhost", "127.0.0.1", "::1"}
        and remote_is_loopback
    )


def send_password_reset_email(recipient, reset_url):
    message = EmailMessage()
    message["Subject"] = "Reset your VIJ.AI password"
    message["From"] = app.config["SMTP_FROM"]
    message["To"] = recipient
    message.set_content(
        "A password reset was requested for your VIJ.AI account.\n\n"
        f"Use this link within 30 minutes to choose a new password:\n{reset_url}\n\n"
        "If you did not request this, you can ignore this email."
    )
    with smtplib.SMTP(
        app.config["SMTP_HOST"], app.config["SMTP_PORT"], timeout=10
    ) as server:
        if app.config["SMTP_USE_TLS"]:
            server.starttls()
        if app.config["SMTP_USERNAME"]:
            server.login(app.config["SMTP_USERNAME"], app.config["SMTP_PASSWORD"])
        server.send_message(message)


@app.get("/")
def home():
    return redirect(url_for("vij_ai") if "user_id" in session else url_for("login"))


@app.after_request
def protect_password_reset_responses(response):
    if request.endpoint in {"forgot_password", "reset_password"}:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("vij_ai"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if len(name) < 2:
            return render_template("register.html", error="Enter your name.", csrf_token=csrf_token())
        if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return render_template("register.html", error="Enter a valid work email.", csrf_token=csrf_token())
        if len(password) < 8:
            return render_template(
                "register.html", error="Use a password with at least 8 characters.", csrf_token=csrf_token()
            )

        db = get_db()
        try:
            cursor = db.execute(
                "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
                (name, email, generate_password_hash(password)),
            )
            db.commit()
        except sqlite3.IntegrityError:
            return render_template(
                "register.html", error="An account with that email already exists.", csrf_token=csrf_token()
            )
        session.clear()
        session.update(user_id=cursor.lastrowid, user_name=name, user_email=email)
        csrf_token()
        return redirect(url_for("vij_ai"))
    return render_template("register.html", csrf_token=csrf_token())


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("forgot_password.html", csrf_token=csrf_token())
    email_configured = password_reset_email_configured()
    dev_link_fallback = not email_configured and local_password_reset_fallback_enabled()
    if not email_configured and not dev_link_fallback:
        app.logger.error("Password reset unavailable because SMTP settings are incomplete")
        return render_template(
            "forgot_password.html",
            csrf_token=csrf_token(),
            error=(
                "Password reset email is not configured. Set SMTP_HOST and SMTP_FROM, "
                "and provide both SMTP_USERNAME and SMTP_PASSWORD if authentication is required."
            ),
        ), 503

    email = request.form.get("email", "").strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return render_template(
            "forgot_password.html",
            csrf_token=csrf_token(),
            error="Enter a valid email address.",
        ), 400

    now = int(time.time())
    reset_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(reset_token.encode("utf-8")).hexdigest()
    should_send = False
    try:
        db = get_db()
        with db:
            db.execute("DELETE FROM password_reset_tokens WHERE expires_at <= ?", (now,))
            user = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            if user:
                latest = db.execute(
                    """
                    SELECT created_epoch FROM password_reset_tokens
                    WHERE user_id = ? ORDER BY created_epoch DESC LIMIT 1
                    """,
                    (user["id"],),
                ).fetchone()
                if latest is None or now - latest["created_epoch"] >= 60:
                    db.execute(
                        """
                        INSERT INTO password_reset_tokens
                            (user_id, token_hash, expires_at, created_epoch)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            user["id"],
                            token_hash,
                            now + app.config["PASSWORD_RESET_TOKEN_TTL_SECONDS"],
                            now,
                        ),
                    )
                    should_send = True
    except sqlite3.Error:
        app.logger.exception("Password reset request could not be stored")
        return render_template(
            "forgot_password.html",
            csrf_token=csrf_token(),
            error="Password reset is temporarily unavailable. Please try again later.",
        ), 503

    dev_reset_url = None
    if should_send:
        reset_url = (
            f"{app.config['PUBLIC_BASE_URL']}"
            f"{url_for('reset_password', token=reset_token)}"
        )
        if dev_link_fallback:
            app.logger.warning("Password reset link generated in local development mode")
            dev_reset_url = reset_url
        else:
            try:
                send_password_reset_email(email, reset_url)
            except (OSError, smtplib.SMTPException, ValueError):
                app.logger.exception("Password reset email delivery failed")
                try:
                    with db:
                        db.execute(
                            "DELETE FROM password_reset_tokens WHERE token_hash = ?",
                            (token_hash,),
                        )
                except sqlite3.Error:
                    app.logger.exception("Undelivered password reset token cleanup failed")
                return render_template(
                    "forgot_password.html",
                    csrf_token=csrf_token(),
                    error="We could not send a reset email right now. Please try again later.",
                ), 503

    return render_template(
        "forgot_password.html",
        csrf_token=csrf_token(),
        message="If an account exists for that email, follow the reset instructions.",
        dev_reset_url=dev_reset_url,
    )


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    token = request.values.get("token", "").strip()
    if len(token) > 200:
        token = ""
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

    if request.method == "GET":
        try:
            db = get_db()
            row = db.execute(
                "SELECT expires_at FROM password_reset_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        except sqlite3.Error:
            app.logger.exception("Password reset token lookup failed")
            return render_template(
                "reset_password.html",
                csrf_token=csrf_token(),
                token=token,
                token_valid=False,
                error="Password reset is temporarily unavailable. Please try again later.",
            ), 503
        token_valid = bool(row and row["expires_at"] > int(time.time()))
        error = None if token_valid else "This reset link is invalid or expired. Request a new one."
        return render_template(
            "reset_password.html",
            csrf_token=csrf_token(),
            token=token,
            token_valid=token_valid,
            error=error,
        ), 200 if token_valid else 400

    password = request.form.get("password", "")
    if len(password) < 8 or len(password) > 128:
        return render_template(
            "reset_password.html",
            csrf_token=csrf_token(),
            token=token,
            token_valid=True,
            error="Use a password between 8 and 128 characters.",
        ), 400

    now = int(time.time())
    updated = False
    try:
        db = get_db()
        with db:
            row = db.execute(
                "SELECT user_id, expires_at FROM password_reset_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row and row["expires_at"] > now:
                deleted = db.execute(
                    """
                    DELETE FROM password_reset_tokens
                    WHERE token_hash = ? AND expires_at > ?
                    """,
                    (token_hash, now),
                )
                if deleted.rowcount == 1:
                    updated_user = db.execute(
                        "UPDATE users SET password_hash = ? WHERE id = ?",
                        (generate_password_hash(password), row["user_id"]),
                    )
                    if updated_user.rowcount != 1:
                        raise sqlite3.IntegrityError(
                            "Password reset token references a missing user"
                        )
                    db.execute(
                        "DELETE FROM password_reset_tokens WHERE user_id = ?",
                        (row["user_id"],),
                    )
                    updated = True
    except sqlite3.Error:
        app.logger.exception("Password reset persistence failed")
        return render_template(
            "reset_password.html",
            csrf_token=csrf_token(),
            token=token,
            token_valid=True,
            error="Your password could not be updated. Please try again later.",
        ), 503

    if not updated:
        return render_template(
            "reset_password.html",
            csrf_token=csrf_token(),
            token=token,
            token_valid=False,
            error="This reset link is invalid or expired. Request a new one.",
        ), 400
    session.clear()
    return redirect(url_for("login", reset="1"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("vij_ai"))
    error = None
    success = "Your password was reset. Sign in with your new password." if request.args.get("reset") == "1" else None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_db().execute(
            "SELECT id, name, email, password_hash FROM users WHERE email = ?", (email,)
        ).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session.update(user_id=user["id"], user_name=user["name"], user_email=user["email"])
            csrf_token()
            return redirect(url_for("vij_ai"))
        error = "Email or password is incorrect."
    return render_template("login.html", error=error, success=success, csrf_token=csrf_token())


@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("vij_ai") if local_auth_bypass_enabled() else url_for("login"))


@app.get("/vij-ai")
@login_required
def vij_ai():
    return render_template("chat.html", user=current_user(), csrf_token=csrf_token())


@app.get("/chat")
def legacy_chat():
    return redirect(url_for("vij_ai"))


@app.get("/api/conversations")
@login_required
def list_conversations():
    rows = get_db().execute(
        """
        SELECT id, title, updated_at FROM conversations
        WHERE user_id = ? ORDER BY updated_at DESC, id DESC
        """,
        (session["user_id"],),
    ).fetchall()
    return jsonify(conversations=[dict(row) for row in rows])


@app.get("/api/conversations/<int:conversation_id>")
@login_required
def get_conversation(conversation_id):
    db = get_db()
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


@app.delete("/api/conversations/<int:conversation_id>")
@login_required
def delete_conversation(conversation_id):
    try:
        db = get_db()
        with db:
            deleted = db.execute(
                "DELETE FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, session["user_id"]),
            )
            if deleted.rowcount != 1:
                app.logger.warning(
                    "Conversation deletion not found: conversation_id=%s user_id=%s",
                    conversation_id,
                    session["user_id"],
                )
                return jsonify(error="Conversation not found."), 404
    except sqlite3.Error as exc:
        app.logger.exception(
            "Conversation deletion failed (conversation_id=%s user_id=%s)",
            conversation_id,
            session["user_id"],
        )
        return jsonify(error=f"Conversation deletion failed: {exc}"), 503
    return jsonify(message="Conversation deleted.", conversation_id=conversation_id)


@app.get("/api/knowledge/sources")
@login_required
def list_knowledge_sources():
    try:
        rows = get_db().execute(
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


@app.delete("/api/knowledge/sources/<source_type>/<int:source_id>")
@login_required
def delete_knowledge_source(source_type, source_id):
    try:
        db = get_db()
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
                app.logger.warning(
                    "Knowledge source deletion not found: source_type=%s source_id=%s user_id=%s",
                    source_type,
                    source_id,
                    session["user_id"],
                )
                return jsonify(error="Knowledge source not found."), 404
            if deleted.rowcount != 1:
                app.logger.warning(
                    "Knowledge source deletion not found: source_type=%s source_id=%s user_id=%s",
                    source_type,
                    source_id,
                    session["user_id"],
                )
                return jsonify(error="Knowledge source not found."), 404
    except sqlite3.Error as exc:
        app.logger.exception(
            "Knowledge source deletion failed (source_type=%s source_id=%s user_id=%s)",
            source_type,
            source_id,
            session["user_id"],
        )
        return jsonify(error=f"Knowledge source deletion failed: {exc}"), 503
    return jsonify(message="Knowledge source deleted.", source_id=source_id)


@app.post("/api/chat")
@login_required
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
        db = get_db()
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


@app.get("/api/search")
@login_required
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


@app.post("/api/documents")
@login_required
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
        db = get_db()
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
    chunk_vectors = embed_documents([text for _page, text in chunks])
    if len(chunk_vectors) != len(chunks):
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
        if chunks:
            db.executemany(
                """
                INSERT INTO vector_chunks
                    (source_id, chunk_index, page_number, text, vector)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (source_id, index, page_number, text, vector)
                    for index, ((page_number, text), vector) in enumerate(
                        zip(chunks, chunk_vectors)
                    )
                ],
            )
    return source_id


@app.post("/api/ingest/policies")
@login_required
def ingest_policy_pdf():
    try:
        filename, raw_content = read_ingestion_upload(".pdf")
        pages = extract_policy_pages(raw_content)
        chunks = chunk_policy_pages(pages)
    except IngestionError as exc:
        return jsonify(error=str(exc)), 400
    try:
        source_id = replace_ingestion_source(
            get_db(), "policy_pdf", filename, session["user_id"], [], chunks
        )
    except EmbeddingError:
        return unavailable_response(
            "The PDF could not be indexed right now. No changes were made; please try again.",
            "PDF embedding generation failed",
        )
    except sqlite3.Error:
        return unavailable_response(
            "The PDF could not be saved. No changes were made; please try again.",
            "PDF ingestion persistence failed",
        )
    return jsonify(
        message=f"Imported {len(pages)} PDF page(s) and stored {len(chunks)} vector chunk(s).",
        source_id=source_id,
        pages=len(pages),
        chunks=len(chunks),
    ), 201


@app.post("/api/ingest/products")
@login_required
def ingest_product_csv():
    try:
        filename, raw_content = read_ingestion_upload(".csv")
        products = parse_product_csv(raw_content)
    except IngestionError as exc:
        return jsonify(error=str(exc)), 400
    chunks = [(None, product_text(product)) for product in products]
    try:
        source_id = replace_ingestion_source(
            get_db(), "product_csv", filename, session["user_id"], products, chunks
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


@app.errorhandler(413)
def request_entity_too_large(_error):
    if request.path.startswith("/api/"):
        return jsonify(error="Documents must be 2 MB or smaller."), 413
    return "Upload too large. Documents must be 2 MB or smaller.", 413


with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() == "true")
