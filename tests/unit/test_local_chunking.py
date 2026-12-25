import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingestion.local_chunking import (
    chunk_text,
    cross_page_policy_chunks,
    seed_disposable_database,
)


class LocalChunkingTests(unittest.TestCase):
    def test_cross_page_policy_chunks_keep_parental_leave_with_section_four(self):
        pages = [
            (1, "4. Annual, Sick & Parental Leave\nAnnual Paid 24 days\nPaid Sick Leave 12 days\nCasual Leave 6 days"),
            (2, "Leave Category Annual Allowance Carryover\nParental Leave 26 weeks (primary) / 4 weeks (secondary)"),
        ]

        chunks = cross_page_policy_chunks(pages)

        parental_chunk = next(chunk for page, chunk in chunks if "26 weeks" in chunk)
        self.assertIn("4. Annual, Sick & Parental Leave", parental_chunk)
        self.assertIn("24 days", parental_chunk)
        self.assertIn("12 days", parental_chunk)
        self.assertIn("6 days", parental_chunk)

    def test_recursive_overlap_chunks_keep_overlap(self):
        text = " ".join(f"word{index}" for index in range(100))

        chunks = chunk_text(
            text,
            strategy="recursive-overlap",
            chunk_chars=220,
            overlap_chars=40,
        )

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 220 for chunk in chunks))
        overlap = next(
            (
                size
                for size in range(40, 0, -1)
                if chunks[0].endswith(chunks[1][:size])
            ),
            0,
        )
        self.assertGreaterEqual(overlap, 10)

    def test_paragraph_aware_chunks_keep_paragraph_boundaries(self):
        text = "First paragraph with policy details.\n\nSecond paragraph with leave details."

        chunks = chunk_text(
            text,
            strategy="paragraph-aware",
            chunk_chars=800,
            overlap_chars=100,
        )

        self.assertEqual(len(chunks), 1)
        self.assertIn("\n\n", chunks[0])

    def test_heading_aware_chunks_split_by_heading(self):
        text = "# Leave\nAnnual leave is 20 days.\n\n# Expenses\nMeals require approval."

        chunks = chunk_text(
            text,
            strategy="heading-aware",
            chunk_chars=800,
            overlap_chars=100,
        )

        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(any(chunk.startswith("# Leave") for chunk in chunks))
        self.assertTrue(any(chunk.startswith("# Expenses") for chunk in chunks))

    def test_seed_disposable_database_never_uses_source_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.sqlite3"
            destination = Path(directory) / "destination.sqlite3"
            db = sqlite3.connect(source)
            db.executescript(
                """
                CREATE TABLE ingestion_sources (
                    id INTEGER PRIMARY KEY,
                    source_type TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    uploaded_by INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (source_type, filename)
                );
                CREATE TABLE vector_chunks (
                    id INTEGER PRIMARY KEY,
                    source_id INTEGER NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    page_number INTEGER,
                    text TEXT NOT NULL,
                    vector BLOB NOT NULL,
                    UNIQUE (source_id, chunk_index)
                );
                """
            )
            db.commit()
            db.close()

            mock_vectors = [bytes(3072)]
            with mock.patch(
                "ingestion.local_chunking.embed_documents",
                return_value=mock_vectors,
            ):
                result = seed_disposable_database(
                    source,
                    destination,
                    text="Employees receive 20 paid leave days annually.",
                    filename="local-sample.pdf",
                    strategy="paragraph-aware",
                    chunk_chars=800,
                    overlap_chars=100,
                )

            self.assertTrue(source.exists())
            self.assertTrue(destination.exists())
            self.assertNotEqual(source, destination)
            self.assertEqual(result["vector_dimensions"], 768)
            db = sqlite3.connect(destination)
            source_count = db.execute("SELECT COUNT(*) FROM ingestion_sources").fetchone()[0]
            chunk_count = db.execute("SELECT COUNT(*) FROM vector_chunks").fetchone()[0]
            db.close()
            self.assertEqual(source_count, 1)
            self.assertEqual(chunk_count, 1)


if __name__ == "__main__":
    unittest.main()
