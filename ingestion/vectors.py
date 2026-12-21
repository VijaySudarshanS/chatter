import hashlib
import math
import re
import struct

from . import embeddings as embedding_provider


VECTOR_DIMENSIONS = 256


def normalize_token(token):
    """Apply conservative singular/plural normalization for retrieval terms."""
    token = token.casefold()
    if len(token) <= 3:
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("s") and not token.endswith(("as", "is", "us", "ss", "ws")):
        return token[:-1]
    return token


def vector_tokens(text):
    return [normalize_token(token) for token in re.findall(r"[a-z0-9]+", text.casefold())]


def vectorize_text(text):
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
    if embedding_provider.gemini_api_key():
        return embedding_provider.gemini_embeddings(texts, "RETRIEVAL_DOCUMENT")
    return [vectorize_text(text) for text in texts]


def embed_query(text):
    if embedding_provider.gemini_api_key():
        return embedding_provider.gemini_embeddings([text], "RETRIEVAL_QUERY")[0]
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
