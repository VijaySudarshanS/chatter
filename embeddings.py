import json
import math
import os
import struct
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
GEMINI_EMBEDDING_DIMENSIONS = 768
GEMINI_EMBEDDING_BYTES = GEMINI_EMBEDDING_DIMENSIONS * 4
GEMINI_EMBEDDING_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_EMBEDDING_MODEL}:batchEmbedContents"
)
GEMINI_EMBEDDING_BATCH_SIZE = 100


class EmbeddingError(ValueError):
    pass


def gemini_api_key():
    return os.environ.get("GEMINI_API_KEY", "").strip()


def gemini_embeddings(texts, task_type):
    api_key = gemini_api_key()
    if not api_key:
        raise EmbeddingError("GEMINI_API_KEY is required for Gemini embeddings.")
    if task_type not in {"RETRIEVAL_QUERY", "RETRIEVAL_DOCUMENT"}:
        raise ValueError("Unsupported Gemini embedding task type.")

    vectors = []
    for offset in range(0, len(texts), GEMINI_EMBEDDING_BATCH_SIZE):
        batch = texts[offset : offset + GEMINI_EMBEDDING_BATCH_SIZE]
        payload = {
            "requests": [
                {
                    "model": f"models/{GEMINI_EMBEDDING_MODEL}",
                    "content": {"parts": [{"text": text}]},
                    "taskType": task_type,
                    "outputDimensionality": GEMINI_EMBEDDING_DIMENSIONS,
                }
                for text in batch
            ]
        }
        request = Request(
            GEMINI_EMBEDDING_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=30) as response:
                result = json.loads(response.read())
        except HTTPError as exc:
            raise EmbeddingError(
                f"Gemini embedding service returned HTTP {exc.code}."
            ) from None
        except (URLError, TimeoutError, OSError):
            raise EmbeddingError("Could not reach the Gemini embedding service.") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise EmbeddingError("Gemini returned an invalid embedding response.") from None

        embeddings = result.get("embeddings") if isinstance(result, dict) else None
        if not isinstance(embeddings, list) or len(embeddings) != len(batch):
            raise EmbeddingError("Gemini returned an incomplete embedding response.")

        for item in embeddings:
            values = item.get("values") if isinstance(item, dict) else None
            if not isinstance(values, list) or len(values) != GEMINI_EMBEDDING_DIMENSIONS:
                raise EmbeddingError("Gemini returned an embedding with invalid dimensions.")
            if any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in values):
                raise EmbeddingError("Gemini returned invalid embedding values.")
            norm = math.sqrt(sum(value * value for value in values))
            if not norm:
                raise EmbeddingError("Gemini returned an empty embedding.")
            normalized = (value / norm for value in values)
            vectors.append(struct.pack(f"<{GEMINI_EMBEDDING_DIMENSIONS}f", *normalized))

    return vectors
