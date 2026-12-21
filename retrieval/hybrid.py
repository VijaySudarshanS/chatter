import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from config import RETRIEVAL_STOPWORDS
from ingestion import vector_tokens
from ingestion.vectors import normalize_token

from .search import retrieval_snippet


def normalize_document_key(
    source_type: str,
    source_id: Any,
    *,
    page_number: int | None = None,
    product_id: str | None = None,
    chunk_index: int | None = None,
) -> str:
    source = str(source_type).strip().casefold()
    identifier = str(source_id).strip().casefold()
    if identifier.isdigit():
        identifier = str(int(identifier))
    if source == "policy_pdf":
        chunk = str(chunk_index if chunk_index is not None else page_number)
    elif source == "product_csv":
        chunk = str(product_id or chunk_index or "")
    else:
        chunk = str(chunk_index or "")
    if chunk.isdigit():
        chunk = str(int(chunk))
    return f"{source}:{identifier}:{chunk.strip().casefold()}"


@dataclass
class SearchHit:
    source_type: str
    source_id: Any
    title: str
    snippet: str
    score: float
    page_number: int | None = None
    product_id: str | None = None
    chunk_index: int | None = None
    similarity: float | None = None
    exact_match: bool = False
    text: str | None = None
    raw_scores: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return normalize_document_key(
            self.source_type,
            self.source_id,
            page_number=self.page_number,
            product_id=self.product_id,
            chunk_index=self.chunk_index,
        )

    def as_result(self) -> dict[str, Any]:
        return {
            "id": self.metadata.get("id", self.key),
            "source_id": self.source_id,
            "source_type": self.source_type,
            "title": self.title,
            "snippet": self.snippet,
            "score": self.score,
            "similarity": self.similarity,
            "exact_match": self.exact_match,
            "page_number": self.page_number,
            "product_id": self.product_id,
            **self.metadata,
        }


class Retriever(Protocol):
    def retrieve(self, query: str, top_k: int) -> list[SearchHit]:
        ...


def is_literal_query(query: str) -> bool:
    if not isinstance(query, str) or not query.strip():
        return True
    if re.search(r"""[\[\]{}()"'_\/\\@#$%^&*+=|~`<>]""", query):
        return True
    if re.search(r"\.(?!\.|$)|[!?](?!$)|[;:,]", query):
        return True
    if re.search(
        r"\b(?:[A-Za-z]{1,6}[-_][A-Za-z0-9]+|"
        r"[A-Za-z0-9]+[-_][A-Za-z]{1,6}|"
        r"[A-Za-z]{2,}\d{2,}|\d{2,}[A-Za-z]+|"
        r"[A-Za-z]{2,}\s+\d+|"
        r"[A-Z][A-Z0-9_-]{4,})\b",
        query,
    ):
        return True
    return False


def _validate_weight(weight: float, label: str) -> float:
    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
        raise ValueError(f"{label} must be a finite non-negative number.")
    value = float(weight)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a finite non-negative number.")
    return value


def _validate_threshold(threshold: float, label: str) -> float:
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise ValueError(f"{label} must be a finite number between 0 and 1.")
    value = float(threshold)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{label} must be a finite number between 0 and 1.")
    return value


def answer_overlap_terms(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return {
        normalize_token(term)
        for term in re.findall(r"(?<![a-z0-9])[a-z0-9]+(?![a-z0-9])", normalized)
        if len(term) >= 3 and normalize_token(term) not in RETRIEVAL_STOPWORDS
    }


def answer_gate(
    query: str,
    hit: SearchHit,
    *,
    min_answer_score: float,
) -> tuple[bool, str, int]:
    minimum_score = _validate_threshold(min_answer_score, "min_answer_score")
    match_type = hit.metadata.get("match_type")
    if match_type == "exact" and hit.exact_match:
        return True, "literal_match", 0

    query_terms = answer_overlap_terms(query)
    source_terms = answer_overlap_terms(hit.text or hit.snippet)
    overlap_count = len(query_terms.intersection(source_terms))
    if hit.score <= minimum_score:
        return False, "score_below_min", overlap_count
    required_overlap = 1 if len(query_terms) <= 1 else 2
    if overlap_count < required_overlap:
        return False, "insufficient_overlap", overlap_count
    return True, "passed", overlap_count


def reciprocal_rank_fusion(
    result_sets: Sequence[Sequence[SearchHit]],
    *,
    k: int = 60,
    weights: Sequence[float] | None = None,
    top_k: int = 10,
) -> list[SearchHit]:
    if isinstance(k, bool) or not isinstance(k, (int, float)) or k <= 0:
        raise ValueError("k must be greater than zero.")
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
        raise ValueError("top_k must be greater than zero.")

    result_sets = list(result_sets)
    if not result_sets:
        return []
    if weights is None:
        weights = [1.0] * len(result_sets)
    else:
        weights = list(weights)
        if len(weights) != len(result_sets):
            raise ValueError("weights must contain one value per retriever.")
    validated_weights = [
        _validate_weight(weight, f"weights[{index}]")
        for index, weight in enumerate(weights)
    ]
    if not any(validated_weights):
        raise ValueError("at least one retrieval weight must be greater than zero.")
    if not any(result_sets):
        return []

    fused: dict[str, dict[str, Any]] = {}
    for result_set, weight in zip(result_sets, validated_weights):
        seen_keys: set[str] = set()
        for rank, hit in enumerate(result_set, start=1):
            key = hit.key
            if key in seen_keys:
                continue
            seen_keys.add(key)
            entry = fused.setdefault(
                key,
                {
                    "hit": hit,
                    "score": 0.0,
                    "metadata": dict(hit.metadata),
                    "similarity": hit.similarity,
                    "exact_match": hit.exact_match,
                    "raw_scores": dict(hit.raw_scores),
                },
            )
            entry["score"] += weight / (float(k) + rank)
            entry["metadata"].update(
                {name: value for name, value in hit.metadata.items() if value is not None}
            )
            if hit.similarity is not None:
                entry["similarity"] = max(
                    hit.similarity,
                    entry["similarity"] if entry["similarity"] is not None else -math.inf,
                )
            entry["exact_match"] = entry["exact_match"] or hit.exact_match
            for retriever, raw_score in hit.raw_scores.items():
                existing = entry["raw_scores"].get(retriever)
                if existing is None or raw_score > existing:
                    entry["raw_scores"][retriever] = raw_score

    ordered = sorted(
        fused.values(),
        key=lambda entry: (
            -entry["score"],
            entry["hit"].title.casefold(),
            entry["hit"].key,
        ),
    )
    merged_hits = []
    for entry in ordered[:top_k]:
        hit = entry["hit"]
        merged_hits.append(
            SearchHit(
                source_type=hit.source_type,
                source_id=hit.source_id,
                title=hit.title,
                snippet=hit.snippet,
                score=entry["score"],
                page_number=hit.page_number,
                product_id=hit.product_id,
                chunk_index=hit.chunk_index,
                similarity=entry["similarity"],
                exact_match=entry["exact_match"],
                text=hit.text,
                raw_scores=entry["raw_scores"],
                metadata=entry["metadata"],
            )
        )
    return merged_hits


class DenseRetriever:
    def __init__(
        self,
        search_fn: Callable[[str, int], Sequence[dict[str, Any]]],
        *,
        score_threshold: float = 0.30,
    ):
        self._search_fn = search_fn
        self._score_threshold = _validate_threshold(
            score_threshold,
            "score_threshold",
        )

    def retrieve(self, query: str, top_k: int) -> list[SearchHit]:
        hits = []
        for result in self._search_fn(query, top_k):
            exact_match = bool(result.get("exact_match"))
            similarity = result.get("similarity")
            if (
                not exact_match
                and not bool(result.get("complete_lexical_match"))
                and (
                    similarity is None
                    or not isinstance(similarity, (int, float))
                    or not math.isfinite(float(similarity))
                    or float(similarity) < self._score_threshold
                )
            ):
                continue
            hits.append(
                SearchHit(
                    source_type=result["source_type"],
                    source_id=result["source_id"],
                    title=result["title"],
                    snippet=result["snippet"],
                    score=float(result["score"]),
                    page_number=result.get("page_number"),
                    product_id=result.get("product_id"),
                    chunk_index=result.get("chunk_index"),
                    similarity=float(similarity) if similarity is not None else None,
                    exact_match=exact_match,
                    text=result.get("text"),
                    raw_scores={"dense": float(result["score"])},
                    metadata={
                        name: value
                        for name, value in result.items()
                        if name
                        not in {
                            "source_type",
                            "source_id",
                            "title",
                            "snippet",
                            "score",
                            "page_number",
                            "product_id",
                            "chunk_index",
                            "similarity",
                            "exact_match",
                            "complete_lexical_match",
                        }
                    },
                )
            )
        return hits


def _bm25_score(
    query_terms: list[str],
    document_terms: list[str],
    document_frequency: Mapping[str, int],
    average_length: float,
    document_count: int,
) -> float:
    frequencies = Counter(document_terms)
    length = len(document_terms)
    query_frequency = Counter(query_terms)
    score = 0.0
    for term, query_count in query_frequency.items():
        frequency = frequencies.get(term, 0)
        if frequency == 0:
            continue
        document_frequency_for_term = document_frequency.get(term, 0)
        inverse_document_frequency = math.log(
            1 + (document_count - document_frequency_for_term + 0.5)
            / (document_frequency_for_term + 0.5)
        )
        normalized_frequency = (
            frequency * 2.2 / (frequency + 1.2 * (0.25 + 0.75 * length / average_length))
        )
        score += query_count * inverse_document_frequency * normalized_frequency
    return score


class SparseRetriever:
    def __init__(self, db_getter: Callable[[], Any]):
        self._db_getter = db_getter

    def retrieve(self, query: str, top_k: int) -> list[SearchHit]:
        query_terms = [
            term
            for term in vector_tokens(query)
            if term not in RETRIEVAL_STOPWORDS
        ]
        if not query_terms:
            return []

        db = self._db_getter()
        rows = db.execute(
            """
            SELECT 'text_document' AS source_type, id AS source_id,
                   title, content AS text, NULL AS page_number,
                   NULL AS product_id, NULL AS chunk_index
            FROM documents
            UNION ALL
            SELECT s.source_type, v.source_id, s.filename, v.text,
                   v.page_number,
                   CASE
                       WHEN s.source_type = 'product_csv'
                       THEN substr(v.text, 13, instr(substr(v.text, 13), char(10)) - 1)
                       ELSE NULL
                   END AS product_id,
                   v.chunk_index
            FROM vector_chunks AS v
            JOIN ingestion_sources AS s ON s.id = v.source_id
            """
        ).fetchall()
        documents = []
        document_frequency: Counter[str] = Counter()
        for row in rows:
            terms = vector_tokens(row["text"])
            documents.append((row, terms))
            document_frequency.update(set(terms))

        if not documents:
            return []
        average_length = sum(len(terms) for _row, terms in documents) / len(documents)
        ranked = []
        for row, terms in documents:
            score = _bm25_score(
                query_terms,
                terms,
                document_frequency,
                average_length,
                len(documents),
            )
            if score <= 0:
                continue
            product_id = row["product_id"]
            exact_match = bool(
                product_id
                and re.search(
                    rf"(?<![a-z0-9]){re.escape(product_id.casefold())}(?![a-z0-9])",
                    query.casefold(),
                )
            )
            ranked.append(
                (
                    score + (1.0 if exact_match else 0.0),
                    SearchHit(
                        source_type=row["source_type"],
                        source_id=row["source_id"],
                        title=row["title"],
                        snippet=retrieval_snippet(row["text"], query),
                        score=score + (1.0 if exact_match else 0.0),
                        page_number=row["page_number"],
                        product_id=product_id,
                        chunk_index=row["chunk_index"],
                        exact_match=exact_match,
                        text=row["text"],
                        raw_scores={"sparse": score + (1.0 if exact_match else 0.0)},
                        metadata={"chunk_index": row["chunk_index"]},
                    ),
                )
            )

        ranked.sort(key=lambda item: (-item[0], item[1].title.casefold(), item[1].key))
        return [hit for _score, hit in ranked[:top_k]]


def _trigrams(text: str) -> set[str]:
    normalized = re.sub(r"\s+", " ", text.casefold()).strip()
    if len(normalized) < 3:
        return set()
    return {normalized[index : index + 3] for index in range(len(normalized) - 2)}


class LiteralRetriever:
    def __init__(
        self,
        db_getter: Callable[[], Any],
        *,
        trigram_threshold: float = 0.50,
        exact_case_sensitive: bool = False,
    ):
        self._db_getter = db_getter
        self._trigram_threshold = _validate_threshold(
            trigram_threshold,
            "trigram_threshold",
        )
        self._exact_case_sensitive = exact_case_sensitive

    def retrieve(self, query: str, top_k: int) -> list[SearchHit]:
        query = query.strip()
        if not query:
            return []

        db = self._db_getter()
        rows = db.execute(
            """
            SELECT 'text_document' AS source_type, id AS source_id,
                   title, content AS text, NULL AS page_number,
                   NULL AS product_id, NULL AS chunk_index
            FROM documents
            UNION ALL
            SELECT s.source_type, v.source_id, s.filename, v.text,
                   v.page_number,
                   CASE
                       WHEN s.source_type = 'product_csv'
                       THEN substr(v.text, 13, instr(substr(v.text, 13), char(10)) - 1)
                       ELSE NULL
                   END AS product_id,
                   v.chunk_index
            FROM vector_chunks AS v
            JOIN ingestion_sources AS s ON s.id = v.source_id
            """
        ).fetchall()

        exact_matches = []
        trigram_matches = []
        query_for_matching = query if self._exact_case_sensitive else query.casefold()
        query_trigrams = _trigrams(query)

        for row in rows:
            raw_text = row["text"]
            text_for_matching = raw_text if self._exact_case_sensitive else raw_text.casefold()
            compact_query = re.sub(r"[^a-z0-9]+", "", query_for_matching)
            compact_text = re.sub(r"[^a-z0-9]+", "", text_for_matching)
            hit = SearchHit(
                source_type=row["source_type"],
                source_id=row["source_id"],
                title=row["title"],
                snippet=retrieval_snippet(raw_text, query),
                score=0.0,
                page_number=row["page_number"],
                product_id=row["product_id"],
                chunk_index=row["chunk_index"],
                text=raw_text,
                raw_scores={"literal": 1.0},
                metadata={"chunk_index": row["chunk_index"], "match_type": "exact"},
            )
            if (
                query_for_matching in text_for_matching
                or (len(compact_query) >= 3 and compact_query in compact_text)
            ):
                hit.score = 1.0
                hit.exact_match = True
                exact_matches.append(hit)
                continue

            if not query_trigrams:
                continue
            text_trigrams = _trigrams(raw_text)
            if not text_trigrams:
                continue
            coverage = len(query_trigrams.intersection(text_trigrams)) / len(query_trigrams)
            if coverage >= self._trigram_threshold:
                hit.score = coverage
                hit.raw_scores["literal"] = coverage
                hit.metadata["match_type"] = "trigram"
                trigram_matches.append(hit)

        matches = exact_matches or trigram_matches
        matches.sort(key=lambda hit: (-hit.score, hit.title.casefold(), hit.key))
        return matches[:top_k]


class HybridRetriever:
    def __init__(
        self,
        dense: Retriever,
        sparse: Retriever,
        *,
        candidate_k: int = 20,
        rrf_k: int = 60,
        dense_weight: float = 1.0,
        sparse_weight: float = 1.0,
    ):
        if isinstance(candidate_k, bool) or not isinstance(candidate_k, int) or candidate_k <= 0:
            raise ValueError("candidate_k must be greater than zero.")
        _validate_weight(dense_weight, "dense_weight")
        _validate_weight(sparse_weight, "sparse_weight")
        if dense_weight == 0 and sparse_weight == 0:
            raise ValueError("at least one retrieval weight must be greater than zero.")
        self._dense = dense
        self._sparse = sparse
        self._candidate_k = candidate_k
        self._rrf_k = rrf_k
        self._dense_weight = float(dense_weight)
        self._sparse_weight = float(sparse_weight)

    def retrieve(self, query: str, top_k: int) -> list[SearchHit]:
        if not re.search(r"[a-z0-9]", query, flags=re.IGNORECASE):
            return []
        dense_hits = self._dense.retrieve(query, self._candidate_k)
        sparse_hits = self._sparse.retrieve(query, self._candidate_k)
        return reciprocal_rank_fusion(
            [dense_hits, sparse_hits],
            k=self._rrf_k,
            weights=[self._dense_weight, self._sparse_weight],
            top_k=top_k,
        )
