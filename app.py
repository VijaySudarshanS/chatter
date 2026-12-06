import hmac
import os
import re
import secrets
import sqlite3
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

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
from werkzeug.utils import secure_filename


BASE_DIR = Path(__file__).resolve().parent
DATABASE = Path(
    os.environ.get("DATABASE_PATH", BASE_DIR / "instance" / "employee_assistant.sqlite3")
).resolve()
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
ALLOWED_DOCUMENT_EXTENSIONS = {".md", ".txt"}

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=MAX_DOCUMENT_BYTES,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() == "true",
    DEMO_MODE=os.environ.get("DEMO_MODE", "").lower() == "true",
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
        CREATE INDEX IF NOT EXISTS idx_conversations_user_updated
            ON conversations(user_id, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_messages_conversation
            ON messages(conversation_id, id);
        """
    )
    db.commit()


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


@app.before_request
def protect_post_requests():
    csrf_token()
    if request.method == "POST":
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        if not hmac.compare_digest(session["csrf_token"], supplied):
            if request.is_json:
                return jsonify(error="Your session expired. Refresh and try again."), 400
            abort(400, description="Invalid form token. Refresh the page and try again.")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith("/api/"):
                return jsonify(error="Please sign in to continue."), 401
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def tokenize(text):
    return re.findall(r"[a-z0-9][a-z0-9'-]*", text.lower())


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


def search_documents(query, limit=4):
    terms = set(tokenize(query))
    if not terms:
        return []

    rows = get_db().execute("SELECT id, title, content FROM documents").fetchall()
    matches = []
    for document in rows:
        for section in document_sections(document["content"]):
            words = tokenize(section)
            word_set = set(words)
            overlap = terms & word_set
            if not overlap:
                continue
            score = len(overlap) / len(terms) + sum(words.count(term) for term in overlap) * 0.04
            if query.strip().lower() in section.lower():
                score += 1
            matches.append(
                {
                    "id": document["id"],
                    "title": document["title"],
                    "snippet": section[:700],
                    "score": score,
                }
            )
    matches.sort(key=lambda result: result["score"], reverse=True)
    return matches[:limit]


def current_user():
    return {
        "id": session["user_id"],
        "name": session["user_name"],
        "email": session["user_email"],
    }


@app.get("/")
def home():
    return redirect(url_for("chat") if "user_id" in session else url_for("login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("chat"))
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
        return redirect(url_for("chat"))
    return render_template("register.html", csrf_token=csrf_token())


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("chat"))
    error = None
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
            return redirect(url_for("chat"))
        error = "Email or password is incorrect."
    return render_template("login.html", error=error, csrf_token=csrf_token())


@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/chat")
@login_required
def chat():
    return render_template("chat.html", user=current_user(), csrf_token=csrf_token())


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
        title = question[:60] + ("..." if len(question) > 60 else "")
        cursor = db.execute(
            "INSERT INTO conversations (user_id, title) VALUES (?, ?)",
            (session["user_id"], title),
        )
        conversation_id = cursor.lastrowid

    results = search_documents(question)
    if results:
        response = (
            "Here’s what I found in your company documents:\n\n"
            f"“{results[0]['snippet']}”\n\n"
            f"Source: {results[0]['title']}"
        )
        if len(results) > 1:
            response += f"\n\nI also found {len(results) - 1} other relevant section(s)."
    else:
        response = (
            "I couldn’t find an answer in the documents currently available. "
            "Try different keywords, or ask your HR or IT team to add the relevant policy document."
        )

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
    db.commit()
    return jsonify(
        conversation_id=conversation_id,
        user_message=question,
        answer=response,
        sources=[{"title": item["title"], "snippet": item["snippet"]} for item in results],
    )


@app.get("/api/search")
@login_required
def search():
    query = request.args.get("q", "").strip()
    if len(query) > 200:
        return jsonify(error="Keep your search under 200 characters."), 400
    return jsonify(results=search_documents(query, limit=8))


@app.post("/api/documents")
@login_required
def upload_document():
    uploaded_file = request.files.get("document")
    if uploaded_file is None or not uploaded_file.filename:
        return jsonify(error="Choose a .txt or .md file to upload."), 400
    filename = secure_filename(uploaded_file.filename)
    if Path(filename).suffix.lower() not in ALLOWED_DOCUMENT_EXTENSIONS:
        return jsonify(error="Only .txt and .md documents are supported."), 400
    raw_content = uploaded_file.stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(raw_content) > MAX_DOCUMENT_BYTES:
        return jsonify(error="Documents must be 2 MB or smaller."), 413
    try:
        content = raw_content.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return jsonify(error="The document must be saved as UTF-8 text."), 400
    if not content:
        return jsonify(error="That document is empty."), 400

    db = get_db()
    db.execute(
        "INSERT INTO documents (title, content, uploaded_by) VALUES (?, ?, ?)",
        (filename, content, session["user_id"]),
    )
    db.commit()
    return jsonify(message=f"{filename} is ready to search.", title=filename), 201


@app.errorhandler(413)
def request_entity_too_large(_error):
    if request.path.startswith("/api/"):
        return jsonify(error="Documents must be 2 MB or smaller."), 413
    return "Upload too large. Documents must be 2 MB or smaller.", 413


with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() == "true")
