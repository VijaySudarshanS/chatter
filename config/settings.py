import os
import re
import secrets
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BASE_DIR / ".env")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

DATABASE = Path(
    os.environ.get("DATABASE_PATH", BASE_DIR / "instance" / "employee_assistant.sqlite3")
).resolve()
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_DOCUMENT_BYTES + 64 * 1024
VECTOR_SIMILARITY_THRESHOLD = 0.10
GEMINI_SIMILARITY_THRESHOLD = 0.30
HYBRID_RRF_K = 60
HYBRID_CANDIDATE_K = 20
HYBRID_DENSE_WEIGHT = 1.0
HYBRID_SPARSE_WEIGHT = 1.0
DENSE_SCORE_THRESHOLD = 0.30
MIN_ANSWER_SCORE = 0.01
LITERAL_TRIGRAM_THRESHOLD = 0.50
LITERAL_EXACT_CASE_SENSITIVE = False
LOCAL_CHUNKING_STRATEGY = os.environ.get(
    "LOCAL_CHUNKING_STRATEGY",
    "recursive-overlap",
).strip().lower()
LOCAL_CHUNK_SIZE_CHARS = int(
    os.environ.get("LOCAL_CHUNK_SIZE_CHARS", "800")
)
LOCAL_CHUNK_OVERLAP_CHARS = int(
    os.environ.get("LOCAL_CHUNK_OVERLAP_CHARS", "100")
)
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "")
RAG_INGEST_QUEUE = os.environ.get("RAG_INGEST_QUEUE", "rag-ingest")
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


def build_app_config():
    return {
        "SECRET_KEY": os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        "MAX_CONTENT_LENGTH": MAX_REQUEST_BYTES,
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": os.environ.get("COOKIE_SECURE", "").lower() == "true",
        "DEMO_MODE": os.environ.get("DEMO_MODE", "").lower() == "true",
        "LOCAL_AUTH_DISABLED": os.environ.get("LOCAL_AUTH_DISABLED", "").lower() == "true",
        "NO_LOGIN": os.environ.get("NO_LOGIN", "true").lower() == "true",
        "PASSWORD_RESET_TOKEN_TTL_SECONDS": 1800,
        "PASSWORD_RESET_DEV_MODE": os.environ.get("PASSWORD_RESET_DEV_MODE", "").lower() == "true",
        "PUBLIC_BASE_URL": os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:5000").rstrip("/"),
        "SMTP_HOST": os.environ.get("SMTP_HOST", ""),
        "SMTP_PORT": int(os.environ.get("SMTP_PORT", "587")),
        "SMTP_USE_TLS": os.environ.get("SMTP_USE_TLS", "true").lower() == "true",
        "SMTP_USERNAME": os.environ.get("SMTP_USERNAME", ""),
        "SMTP_PASSWORD": os.environ.get("SMTP_PASSWORD", ""),
        "SMTP_FROM": os.environ.get("SMTP_FROM", ""),
        "HYBRID_RRF_K": int(os.environ.get("HYBRID_RRF_K", str(HYBRID_RRF_K))),
        "HYBRID_CANDIDATE_K": int(
            os.environ.get("HYBRID_CANDIDATE_K", str(HYBRID_CANDIDATE_K))
        ),
        "HYBRID_DENSE_WEIGHT": float(
            os.environ.get("HYBRID_DENSE_WEIGHT", str(HYBRID_DENSE_WEIGHT))
        ),
        "HYBRID_SPARSE_WEIGHT": float(
            os.environ.get("HYBRID_SPARSE_WEIGHT", str(HYBRID_SPARSE_WEIGHT))
        ),
        "DENSE_SCORE_THRESHOLD": float(
            os.environ.get("DENSE_SCORE_THRESHOLD", str(DENSE_SCORE_THRESHOLD))
        ),
        "MIN_ANSWER_SCORE": float(
            os.environ.get("MIN_ANSWER_SCORE", str(MIN_ANSWER_SCORE))
        ),
        "LITERAL_TRIGRAM_THRESHOLD": float(
            os.environ.get(
                "LITERAL_TRIGRAM_THRESHOLD",
                str(LITERAL_TRIGRAM_THRESHOLD),
            )
        ),
        "LITERAL_EXACT_CASE_SENSITIVE": os.environ.get(
            "LITERAL_EXACT_CASE_SENSITIVE",
            str(LITERAL_EXACT_CASE_SENSITIVE),
        ).lower()
        == "true",
        "LOCAL_CHUNKING_STRATEGY": os.environ.get(
            "LOCAL_CHUNKING_STRATEGY",
            LOCAL_CHUNKING_STRATEGY,
        ).strip().lower(),
        "LOCAL_CHUNK_SIZE_CHARS": int(
            os.environ.get("LOCAL_CHUNK_SIZE_CHARS", str(LOCAL_CHUNK_SIZE_CHARS))
        ),
        "LOCAL_CHUNK_OVERLAP_CHARS": int(
            os.environ.get("LOCAL_CHUNK_OVERLAP_CHARS", str(LOCAL_CHUNK_OVERLAP_CHARS))
        ),
        "RABBITMQ_URL": os.environ.get("RABBITMQ_URL", RABBITMQ_URL),
        "RAG_INGEST_QUEUE": os.environ.get("RAG_INGEST_QUEUE", RAG_INGEST_QUEUE),
    }
