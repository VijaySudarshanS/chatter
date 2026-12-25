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
from urllib.parse import urlsplit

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
from werkzeug.security import check_password_hash, generate_password_hash

from api.handlers import (
    delete_conversation,
    delete_knowledge_source,
    get_conversation,
    ingest_policy_pdf,
    ingest_product_csv,
    list_conversations,
    list_knowledge_sources,
    read_ingestion_upload,
    replace_ingestion_source,
    request_entity_too_large,
    search,
    send_message,
    upload_document,
)
from api.errors import unavailable_response
from api.routes import register_routes
from config import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    DATABASE,
    GEMINI_SIMILARITY_THRESHOLD,
    MAX_DOCUMENT_BYTES,
    MAX_REQUEST_BYTES,
    MULTI_SOURCE_REQUEST_RE,
    RETRIEVAL_STOPWORDS,
    VECTOR_SIMILARITY_THRESHOLD,
    build_app_config,
)
from ingestion import (
    IngestionError,
    chunk_policy_pages,
    embed_documents,
    extract_docx_text,
    extract_policy_pages,
    parse_product_csv,
    product_text,
    vectorize_text,
    vector_tokens,
)
from ingestion.embeddings import (
    GEMINI_EMBEDDING_BYTES,
    EmbeddingError,
    gemini_api_key,
    gemini_embeddings,
)
from retrieval import (
    citation_for,
    document_sections,
    minimum_term_overlap,
    product_id_from_chunk,
    product_id_matches_query,
    requests_multiple_sources,
    retrieval_query_error,
    retrieval_snippet,
    retrieval_terms,
    retrieve_context,
    search_documents,
    search_vector_chunks,
)

app = Flask(__name__)
app.config.update(build_app_config())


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
    if app.config.get("NO_LOGIN", False):
        return True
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
    return redirect(url_for("vij_ai"))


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
    if app.config.get("NO_LOGIN", False):
        return redirect(url_for("vij_ai"))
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


@app.get("/vij-ai.")
def punctuation_chat_alias():
    return redirect(url_for("vij_ai"))


register_routes(app)


with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() == "true")