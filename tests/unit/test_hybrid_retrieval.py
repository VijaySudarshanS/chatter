import unittest
import sqlite3

from retrieval import (
    DenseRetriever,
    HybridRetriever,
    LiteralRetriever,
    Retriever,
    SearchHit,
    answer_overlap_terms,
    reciprocal_rank_fusion,
    is_literal_query,
)


def hit(key: str, *, score: float = 1.0, metadata=None) -> SearchHit:
    source_type, source_id, chunk = key.split(":", 2)
    return SearchHit(
        source_type=source_type,
        source_id=source_id,
        title=f"Document {source_id}",
        snippet=f"Snippet {source_id}",
        score=score,
        page_number=int(chunk) if source_type == "policy_pdf" else None,
        product_id=chunk if source_type == "product_csv" else None,
        chunk_index=int(chunk) if source_type == "text_document" else None,
        metadata=metadata or {},
    )


class StubRetriever:
    def __init__(self, hits):
        self.hits = hits
        self.calls = []

    def retrieve(self, query: str, top_k: int) -> list[SearchHit]:
        self.calls.append((query, top_k))
        return self.hits[:top_k]


class ReciprocalRankFusionTests(unittest.TestCase):
    def test_rrf_orders_hits_that_appear_in_both_lists_first(self):
        dense = [hit("policy_pdf:1:1"), hit("policy_pdf:2:1")]
        sparse = [hit("policy_pdf:1:1"), hit("policy_pdf:3:1")]

        results = reciprocal_rank_fusion([dense, sparse], k=60, top_k=3)

        self.assertEqual([result.key for result in results], [
            "policy_pdf:1:1",
            "policy_pdf:2:1",
            "policy_pdf:3:1",
        ])

    def test_rrf_applies_weights(self):
        dense = [hit("policy_pdf:1:1")]
        sparse = [hit("policy_pdf:2:1")]

        results = reciprocal_rank_fusion(
            [dense, sparse],
            k=60,
            weights=[10.0, 1.0],
            top_k=2,
        )

        self.assertEqual(results[0].key, "policy_pdf:1:1")
        self.assertGreater(results[0].score, results[1].score)

    def test_rrf_deduplicates_by_normalized_key_and_merges_metadata(self):
        dense = [hit("policy_pdf:1:1", metadata={"dense": True})]
        sparse = [hit("policy_pdf:01:01", metadata={"sparse": True})]

        results = reciprocal_rank_fusion([dense, sparse], k=60, top_k=10)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].metadata["dense"], True)
        self.assertEqual(results[0].metadata["sparse"], True)

    def test_rrf_rejects_invalid_k_and_weights(self):
        self.assertEqual(reciprocal_rank_fusion([]), [])
        self.assertEqual(reciprocal_rank_fusion([[], []]), [])
        with self.assertRaises(ValueError):
            reciprocal_rank_fusion([], k=0)
        with self.assertRaises(ValueError):
            reciprocal_rank_fusion([[hit("policy_pdf:1:1")]], weights=[-1.0])
        with self.assertRaises(ValueError):
            reciprocal_rank_fusion([[hit("policy_pdf:1:1")]], weights=[0.0])

    def test_hybrid_skips_empty_queries_and_handles_missing_retriever_results(self):
        dense = StubRetriever([])
        sparse = StubRetriever([hit("text_document:1:1")])
        hybrid = HybridRetriever(dense, sparse, candidate_k=4)

        self.assertEqual(hybrid.retrieve("!!!", top_k=3), [])
        dense.calls.clear()
        sparse.calls.clear()

        results = hybrid.retrieve("leave policy", top_k=3)

        self.assertEqual([result.key for result in results], ["text_document:1:1"])
        self.assertEqual(dense.calls, [("leave policy", 4)])
        self.assertEqual(sparse.calls, [("leave policy", 4)])

    def test_literal_query_detector_flags_symbols_ids_and_empty_queries(self):
        self.assertTrue(is_literal_query(""))
        self.assertTrue(is_literal_query("   "))
        self.assertTrue(is_literal_query('["leave", "policy"]'))
        self.assertTrue(is_literal_query("ZZZ_999_NO_DOC"))
        self.assertTrue(is_literal_query("ZZZNO"))
        self.assertTrue(is_literal_query("foo.bar"))
        self.assertFalse(is_literal_query("How do I request leave?"))
        self.assertFalse(
            is_literal_query(
                "This is aspect of time which also can be interpreted as life "
                "with respect tothe aspect of time..."
            )
        )
        self.assertTrue(is_literal_query("SKU-123"))
        self.assertFalse(is_literal_query("How do I request leave"))

    def test_answer_overlap_tokens_use_normalized_word_boundaries(self):
        terms = answer_overlap_terms("Life—with respect tothe aspect of time.")

        self.assertIn("life", terms)
        self.assertIn("respect", terms)
        self.assertIn("aspect", terms)
        self.assertIn("time", terms)
        self.assertIn("tothe", terms)
        self.assertNotIn("to", terms)
        self.assertNotIn("the", terms)

    def test_literal_retriever_returns_no_result_for_absent_string(self):
        db = self.literal_database()
        retriever = LiteralRetriever(lambda: db)

        self.assertEqual(retriever.retrieve("ZZZ_999_NO_DOC", top_k=5), [])

    def test_literal_retriever_finds_raw_array_text_without_dense_fallback(self):
        db = self.literal_database()
        retriever = LiteralRetriever(lambda: db)

        results = retriever.retrieve('["leave", "policy"]', top_k=5)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "code-guide.txt")
        self.assertTrue(results[0].exact_match)
        self.assertEqual(results[0].metadata["match_type"], "exact")

    def test_dense_retriever_filters_low_similarity_hits(self):
        dense = DenseRetriever(
            lambda _query, _top_k: [
                {
                    "source_type": "policy_pdf",
                    "source_id": 1,
                    "title": "weak.pdf",
                    "snippet": "Weakly related text.",
                    "score": 0.15,
                    "similarity": 0.15,
                    "exact_match": False,
                    "page_number": 1,
                    "product_id": None,
                }
            ],
            score_threshold=0.30,
        )

        self.assertEqual(dense.retrieve("unrelated query", top_k=5), [])

    @staticmethod
    def literal_database():
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE documents (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                content TEXT NOT NULL
            );
            CREATE TABLE ingestion_sources (
                id INTEGER PRIMARY KEY,
                source_type TEXT NOT NULL,
                filename TEXT NOT NULL
            );
            CREATE TABLE vector_chunks (
                source_id INTEGER NOT NULL,
                chunk_index INTEGER NOT NULL,
                page_number INTEGER,
                text TEXT NOT NULL
            );
            INSERT INTO documents (id, title, content)
            VALUES (1, 'code-guide.txt', 'Use ["leave", "policy"] as the exact array.');
            """
        )
        return db


if __name__ == "__main__":
    unittest.main()
