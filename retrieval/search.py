import re
from bisect import bisect_left

from config import (
    GEMINI_SIMILARITY_THRESHOLD,
    MULTI_SOURCE_REQUEST_RE,
    RETRIEVAL_STOPWORDS,
    VECTOR_SIMILARITY_THRESHOLD,
)
from ingestion import (
    cosine_similarity,
    vector_tokens,
    vectorize_text,
)
from ingestion.embeddings import GEMINI_EMBEDDING_BYTES, gemini_api_key, gemini_embeddings
from ingestion.vectors import normalize_token


def tokenize(text):
    return re.findall(r"[a-z0-9][a-z0-9'-]*", text.lower())


def retrieval_terms(text):
    return [term for term in vector_tokens(text) if term not in RETRIEVAL_STOPWORDS]


def minimum_term_overlap(query_term_count):
    if query_term_count <= 1:
        return 1
    return max(2, (query_term_count + 3) // 4)


def retrieval_snippet(text, query, max_chars=420):
    content = re.sub(r"\s+", " ", text).strip()
    terms = set(retrieval_terms(query))
    if not terms:
        return content if len(content) <= max_chars else content[:max_chars].rstrip() + "..."

    sentences = [
        sentence.group().strip()
        for sentence in re.finditer(r"[^.!?]+(?:[.!?]|$)", content)
        if sentence.group().strip()
        and terms.intersection(retrieval_terms(sentence.group()))
    ]
    if sentences:
        excerpt = " ".join(sentences[:2])
        if len(excerpt) <= max_chars:
            return excerpt
        content = excerpt

    positions = [
        (match.start(), match.group())
        for match in re.finditer(r"[a-z0-9]+", content.casefold())
        if normalize_token(match.group()) in terms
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

    from app import get_db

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

    from app import app, get_db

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
    if has_gemini_vectors and gemini_api_key():
        try:
            gemini_query_vector = gemini_embeddings([query], "RETRIEVAL_QUERY")[0]
        except Exception:
            app.logger.warning(
                "Gemini query embedding failed; falling back to local vector/lexical matching"
            )
            gemini_query_vector = None

    normalized_query = " ".join(query.strip().casefold().split())
    matches = []
    gemini_chunk_scores = []
    for row in rows:
        is_gemini_vector = (
            len(row["vector"]) == GEMINI_EMBEDDING_BYTES
            and gemini_query_vector is not None
        )
        if is_gemini_vector:
            similarity = cosine_similarity(gemini_query_vector, row["vector"])
            gemini_chunk_scores.append(
                {
                    "chunk_id": row["chunk_index"],
                    "source_id": row["source_id"],
                    "page_number": row["page_number"],
                    "product_id": product_id_from_chunk(row["text"])
                    if row["source_type"] == "product_csv"
                    else None,
                    "similarity": round(similarity, 6),
                }
            )
        elif len(row["vector"]) == len(query_vector) and any(query_vector):
            similarity = cosine_similarity(query_vector, row["vector"])
        else:
            similarity = 0.0

        product_id = (
            product_id_from_chunk(row["text"])
            if row["source_type"] == "product_csv"
            else None
        )
        exact_match = product_id_matches_query(product_id, query)
        document_terms = set(retrieval_terms(row["text"]))
        overlap = query_terms.intersection(document_terms)
        complete_lexical_match = bool(query_terms) and query_terms.issubset(document_terms)
        substring_match = (
            bool(normalized_query)
            and normalized_query in " ".join(row["text"].casefold().split())
        )

        if not exact_match:
            if is_gemini_vector:
                if similarity < GEMINI_SIMILARITY_THRESHOLD and not (
                    complete_lexical_match or substring_match
                ):
                    continue
            else:
                has_sufficient_overlap = bool(query_terms) and len(overlap) >= minimum_overlap
                if not (
                    has_sufficient_overlap
                    or complete_lexical_match
                    or substring_match
                    or similarity >= VECTOR_SIMILARITY_THRESHOLD
                ):
                    continue

        lexical_ratio = (len(overlap) / len(query_terms)) if query_terms else 0.0
        score = (
            1.0
            if exact_match
            else max(
                similarity,
                lexical_ratio,
                0.75 if substring_match else 0.0,
            )
        )
        matches.append(
            {
                "id": f"{row['source_type']}:{row['source_id']}:{row['chunk_index']}",
                "source_id": row["source_id"],
                "source_type": row["source_type"],
                "title": row["filename"],
                "snippet": retrieval_snippet(row["text"], query),
                "text": row["text"],
                "score": score,
                "similarity": similarity,
                "exact_match": exact_match or substring_match,
                "complete_lexical_match": complete_lexical_match,
                "page_number": row["page_number"],
                "product_id": product_id,
                "chunk_index": row["chunk_index"],
            }
        )

    if gemini_chunk_scores:
        gemini_chunk_scores.sort(
            key=lambda item: (-item["similarity"], item["source_id"], item["chunk_id"])
        )
        app.logger.debug(
            "RAG Gemini chunk scores after query embedding: query=%r candidates=%s",
            query,
            gemini_chunk_scores[:20],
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
            key = (
                match["source_type"],
                match["source_id"],
                match.get("chunk_index", match["page_number"]),
            )
        else:
            key = (
                match["source_type"],
                match["source_id"],
                (match["product_id"] or "").casefold(),
            )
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
    from app import app, get_db
    from .hybrid import (
        DenseRetriever,
        HybridRetriever,
        LiteralRetriever,
        SparseRetriever,
        answer_gate,
        is_literal_query,
    )

    if is_literal_query(query):
        literal = LiteralRetriever(
            get_db,
            trigram_threshold=app.config["LITERAL_TRIGRAM_THRESHOLD"],
            exact_case_sensitive=app.config["LITERAL_EXACT_CASE_SENSITIVE"],
        )
        hits = literal.retrieve(query, top_k=limit)
    else:
        hybrid = HybridRetriever(
            DenseRetriever(
                lambda text, top_k: search_vector_chunks(text, limit=top_k),
                score_threshold=app.config["DENSE_SCORE_THRESHOLD"],
            ),
            SparseRetriever(get_db),
            candidate_k=app.config["HYBRID_CANDIDATE_K"],
            rrf_k=app.config["HYBRID_RRF_K"],
            dense_weight=app.config["HYBRID_DENSE_WEIGHT"],
            sparse_weight=app.config["HYBRID_SPARSE_WEIGHT"],
        )
        hits = hybrid.retrieve(query, top_k=limit)

    if hits:
        top_hit = hits[0]
        top_passed, top_detail, overlap_count = answer_gate(
            query,
            top_hit,
            min_answer_score=app.config["MIN_ANSWER_SCORE"],
        )
        raw_score = max(top_hit.raw_scores.values(), default=top_hit.score)
        app.logger.warning(
            "RAG answer gate: query=%r doc_id=%s raw_score=%s "
            "retrieval_score=%s overlap_count=%s gate_reason=%s gate_detail=%s",
            query,
            top_hit.key,
            round(raw_score, 6),
            round(top_hit.score, 6),
            overlap_count,
            "passed" if top_passed else "abstained",
            top_detail,
        )
        if not top_passed:
            hits = []
        else:
            hits = [
                hit
                for hit in hits
                if answer_gate(
                    query,
                    hit,
                    min_answer_score=app.config["MIN_ANSWER_SCORE"],
                )[0]
            ]
    else:
        app.logger.warning(
            "RAG answer gate: query=%r doc_id=%s raw_score=%s "
            "retrieval_score=%s overlap_count=%s gate_reason=%s gate_detail=%s",
            query,
            None,
            None,
            None,
            0,
            "abstained",
            "no_candidates",
        )

    results = [hit.as_result() for hit in hits]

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


def retrieval_query_error(query):
    terms = tokenize(query)
    if len("".join(terms)) < 2:
        return "Enter at least two searchable letters or numbers."
    return None
