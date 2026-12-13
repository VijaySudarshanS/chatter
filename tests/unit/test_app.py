import io
import hashlib
import json
import os
import re
import sqlite3
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

from pypdf import PdfWriter

import embeddings
import ingestion
from ingestion import embeddings as ingestion_embeddings

DATABASE_PATH = Path(tempfile.gettempdir()) / f"relay-tests-{os.getpid()}.sqlite3"
os.environ["DATABASE_PATH"] = str(DATABASE_PATH)

import app


class EmployeeAssistantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.app.config.update(
            TESTING=True,
            SECRET_KEY="test-secret",
            LOCAL_AUTH_DISABLED=False,
            DEMO_MODE=False,
        )
        with app.app.app_context():
            app.init_db()

    @classmethod
    def tearDownClass(cls):
        if DATABASE_PATH.exists():
            DATABASE_PATH.unlink()

    def setUp(self):
        self.app_gemini_key_patch = mock.patch.object(
            app, "gemini_api_key", return_value=""
        )
        self.ingestion_gemini_key_patch = mock.patch.object(
            ingestion_embeddings, "gemini_api_key", return_value=""
        )
        self.app_gemini_key_patch.start()
        self.ingestion_gemini_key_patch.start()
        self.addCleanup(self.app_gemini_key_patch.stop)
        self.addCleanup(self.ingestion_gemini_key_patch.stop)
        with app.app.app_context():
            db = app.get_db()
            db.execute("DELETE FROM ingestion_sources")
            db.execute("DELETE FROM messages")
            db.execute("DELETE FROM conversations")
            db.execute("DELETE FROM documents")
            db.execute("DELETE FROM users")
            db.commit()
        self.client = app.app.test_client()

    def csrf_from_page(self, path):
        response = self.client.get(path)
        match = re.search(rb'name="csrf_token" value="([^"]+)"', response.data)
        self.assertIsNotNone(match)
        return match.group(1).decode()

    def register(self, name, email):
        token = self.csrf_from_page("/register")
        return self.client.post(
            "/register",
            data={
                "csrf_token": token,
                "name": name,
                "email": email,
                "password": "safe-test-password",
            },
        )

    def test_local_auth_bypass_skips_login_only_for_loopback_development(self):
        with mock.patch.dict(
            app.app.config,
            {"LOCAL_AUTH_DISABLED": True, "DEMO_MODE": False},
        ):
            home = self.client.get("/")
            self.assertEqual(home.status_code, 302)
            self.assertTrue(home.headers["Location"].endswith("/vij-ai"))

            page = self.client.get("/vij-ai")
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"Local session", page.data)
            self.assertIn(b"Loopback only", page.data)
            self.assertNotIn(b"Sign out", page.data)
            self.assertNotIn(b"local-development@localhost.invalid", page.data)

            login_page = self.client.get("/login")
            self.assertEqual(login_page.status_code, 302)
            self.assertTrue(login_page.headers["Location"].endswith("/vij-ai"))
            self.assertEqual(
                self.client.get("/api/conversations").status_code,
                200,
            )

            external_request = self.client.get(
                "/api/conversations",
                environ_overrides={"REMOTE_ADDR": "198.51.100.10"},
            )
            self.assertEqual(external_request.status_code, 401)

        with mock.patch.dict(
            app.app.config,
            {"LOCAL_AUTH_DISABLED": True, "DEMO_MODE": True},
        ):
            public_demo = self.client.get("/vij-ai")
            self.assertEqual(public_demo.status_code, 302)
            self.assertTrue(public_demo.headers["Location"].endswith("/login"))

    def token_from_session(self):
        with self.client.session_transaction() as state:
            return state["csrf_token"]

    @staticmethod
    def reset_mail_config():
        return {
            "SMTP_HOST": "smtp.example.test",
            "SMTP_PORT": 587,
            "SMTP_USE_TLS": True,
            "SMTP_USERNAME": "relay@example.test",
            "SMTP_PASSWORD": "smtp-test-password",
            "SMTP_FROM": "relay@example.test",
            "PUBLIC_BASE_URL": "http://localhost:5000",
        }

    @staticmethod
    def text_pdf(text):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        ]
        pdf = bytearray(b"%PDF-1.4\n")
        offsets = [0]
        for object_number, body in enumerate(objects, start=1):
            offsets.append(len(pdf))
            pdf.extend(f"{object_number} 0 obj\n".encode() + body + b"\nendobj\n")
        xref_offset = len(pdf)
        pdf.extend(f"xref\n0 {len(offsets)}\n".encode())
        pdf.extend(b"0000000000 65535 f \n")
        for offset in offsets[1:]:
            pdf.extend(f"{offset:010d} 00000 n \n".encode())
        pdf.extend(
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
        )
        return bytes(pdf)

    @staticmethod
    def text_docx(text):
        paragraphs = "".join(
            "<w:p><w:r><w:t xml:space=\"preserve\">"
            f"{escape(paragraph)}"
            "</w:t></w:r></w:p>"
            for paragraph in text.splitlines()
        )
        document_xml = (
            "<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
            "<w:document xmlns:w=\"http://schemas.openxmlformats.org/"
            "wordprocessingml/2006/main\"><w:body>"
            f"{paragraphs}<w:sectPr/></w:body></w:document>"
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", document_xml)
        return buffer.getvalue()

    def test_registration_requires_csrf_and_authenticates_employee(self):
        token = self.csrf_from_page("/register")
        rejected = self.client.post(
            "/register",
            data={"name": "Alex Morgan", "email": "alex@example.com", "password": "safe-test-password"},
        )
        self.assertEqual(rejected.status_code, 400)

        response = self.client.post(
            "/register",
            data={
                "csrf_token": token,
                "name": "Alex Morgan",
                "email": "alex@example.com",
                "password": "safe-test-password",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/vij-ai").status_code, 200)

    def test_document_search_answers_from_uploaded_document_and_saves_history(self):
        self.register("Alex Morgan", "alex@example.com")
        response = self.client.post(
            "/api/documents",
            data={
                "document": (
                    io.BytesIO(b"Paid leave requests are submitted through the People portal."),
                    "leave-policy.txt",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201)
        results = self.client.get("/api/search?q=paid+leave").json["results"]
        self.assertEqual(results[0]["title"], "leave-policy.txt")

        response = self.client.post(
            "/api/chat",
            json={"message": "How do I request paid leave?"},
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("People portal", response.json["answer"])
        history = self.client.get(f"/api/conversations/{response.json['conversation_id']}")
        self.assertEqual(len(history.json["messages"]), 2)

    def test_literal_search_uses_raw_text_without_dense_fallback(self):
        self.register("Alex Morgan", "alex@example.com")
        uploaded = self.client.post(
            "/api/documents",
            data={
                "document": (
                    io.BytesIO(b'Use ["leave", "policy"] as the exact array.'),
                    "code-guide.txt",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)

        with mock.patch(
            "retrieval.search.search_vector_chunks",
            side_effect=AssertionError("dense retrieval should not run"),
        ):
            absent = self.client.get(
                "/api/search",
                query_string={"q": "ZZZ_999_NO_DOC"},
            )
            literal = self.client.get(
                "/api/search",
                query_string={"q": '["leave", "policy"]'},
            )

        self.assertEqual(absent.status_code, 200)
        self.assertEqual(absent.json["results"], [])
        self.assertEqual(literal.status_code, 200)
        self.assertEqual(literal.json["results"][0]["title"], "code-guide.txt")

    def test_unrelated_single_word_abstains_without_source_citation(self):
        self.register("Alex Morgan", "alex@example.com")
        unrelated_dense_hit = {
            "source_type": "policy_pdf",
            "source_id": 7,
            "title": "leave-policy.pdf",
            "snippet": "Paid leave requires manager approval.",
            "text": "Paid leave requires manager approval.",
            "score": 0.20,
            "similarity": 0.20,
            "exact_match": False,
            "page_number": 1,
            "product_id": None,
        }
        with mock.patch.dict(app.app.config, {"DENSE_SCORE_THRESHOLD": 0.10}):
            with self.assertLogs(app.app.logger.name, level="INFO") as logged:
                with mock.patch(
                    "retrieval.search.search_vector_chunks",
                    return_value=[unrelated_dense_hit],
                ), mock.patch(
                    "retrieval.hybrid.SparseRetriever.retrieve",
                    return_value=[],
                ):
                    response = self.client.post(
                        "/api/chat",
                        json={"message": "banana"},
                        headers={"X-CSRF-Token": self.token_from_session()},
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["sources"], [])
        self.assertIn("couldn’t find supporting information", response.json["answer"])
        gate_log = "\n".join(logged.output)
        self.assertIn("query='banana'", gate_log)
        self.assertIn("doc_id=policy_pdf:7:1", gate_log)
        self.assertIn("gate_reason=abstained", gate_log)

    def test_off_topic_prose_abstains_without_source_citation(self):
        self.register("Alex Morgan", "alex@example.com")
        unrelated_dense_hit = {
            "source_type": "policy_pdf",
            "source_id": 8,
            "title": "AADK1.pdf",
            "snippet": "AADK1 contains an unrelated internal document.",
            "text": "AADK1 contains an unrelated internal document.",
            "score": 0.95,
            "similarity": 0.95,
            "exact_match": False,
            "page_number": 1,
            "product_id": None,
        }
        query = (
            "This is aspect of time which also can be interpreted as life "
            "with respect tothe aspect of time"
        )
        with mock.patch.dict(app.app.config, {"DENSE_SCORE_THRESHOLD": 0.10}):
            with self.assertLogs(app.app.logger.name, level="INFO") as logged:
                with mock.patch(
                    "retrieval.search.search_vector_chunks",
                    return_value=[unrelated_dense_hit],
                ), mock.patch(
                    "retrieval.hybrid.SparseRetriever.retrieve",
                    return_value=[],
                ):
                    response = self.client.post(
                        "/api/chat",
                        json={"message": query},
                        headers={"X-CSRF-Token": self.token_from_session()},
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["sources"], [])
        self.assertIn("couldn’t find supporting information", response.json["answer"])
        gate_log = "\n".join(logged.output)
        self.assertIn("overlap_count=0", gate_log)
        self.assertIn("gate_reason=abstained", gate_log)
        self.assertIn("insufficient_overlap", gate_log)

    def test_vector_retrieval_uses_vector_tokenization_for_hyphenated_queries(self):
        self.register("Alex Morgan", "alex@example.com")
        uploaded = self.client.post(
            "/api/ingest/policies",
            data={
                "document": (
                    io.BytesIO(self.text_pdf("Paid leave requests are submitted through the People portal.")),
                    "leave-policy.pdf",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)

        response = self.client.get("/api/search?q=paid-leave")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["results"][0]["title"], "leave-policy.pdf")

    def test_gemini_embeddings_do_not_bypass_answer_gate_without_overlap(self):
        self.register("Alex Morgan", "alex@example.com")

        class EmbeddingResponse:
            def __enter__(self):
                return self

            def __exit__(self, _type, _value, _traceback):
                return False

            def read(self):
                return json.dumps(
                    {
                        "embeddings": [
                            {"values": [1.0] + [0.0] * 767}
                            for _request in requests_body["requests"]
                        ]
                    }
                ).encode("utf-8")

        requests_seen = []

        def fake_urlopen(request, timeout):
            self.assertEqual(timeout, 30)
            self.assertEqual(
                request.get_header("X-goog-api-key"),
                "unit-test-key-not-a-real-credential",
            )
            requests_body.clear()
            requests_body.update(json.loads(request.data))
            requests_seen.extend(requests_body["requests"])
            return EmbeddingResponse()

        requests_body = {}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "unit-test-key-not-a-real-credential"}):
            with mock.patch.object(
                app, "gemini_api_key", return_value="unit-test-key-not-a-real-credential"
            ):
                with mock.patch.object(
                    ingestion_embeddings,
                    "gemini_api_key",
                    return_value="unit-test-key-not-a-real-credential",
                ):
                    with mock.patch.object(
                        ingestion_embeddings, "urlopen", side_effect=fake_urlopen
                    ):
                        uploaded = self.client.post(
                            "/api/ingest/policies",
                            data={
                                "document": (
                                    io.BytesIO(
                                        self.text_pdf(
                                            "Employees may work from home under the remote-work policy."
                                        )
                                    ),
                                    "remote-work.pdf",
                                )
                            },
                            headers={"X-CSRF-Token": self.token_from_session()},
                            content_type="multipart/form-data",
                        )
                        self.assertEqual(uploaded.status_code, 201, uploaded.json)
                        result = self.client.get(
                            "/api/search?q=telecommuting+arrangements"
                        )

        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json["results"], [])
        self.assertEqual(
            [request["taskType"] for request in requests_seen],
            ["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"],
        )
        with app.app.app_context():
            stored = app.get_db().execute(
                "SELECT vector FROM vector_chunks WHERE source_id = ?",
                (uploaded.json["source_id"],),
            ).fetchone()
        self.assertEqual(len(stored["vector"]), embeddings.GEMINI_EMBEDDING_BYTES)

    def test_pdf_search_snippet_includes_the_matching_passage_not_only_page_start(self):
        self.register("Alex Morgan", "alex@example.com")
        page_text = (
            "General handbook introduction and routine workplace details. " * 18
            + "Paid leave requests are submitted through the People portal."
        )
        uploaded = self.client.post(
            "/api/ingest/policies",
            data={
                "document": (
                    io.BytesIO(self.text_pdf(page_text)),
                    "long-leave-policy.pdf",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)

        response = self.client.get("/api/search?q=paid+leave+requests")
        self.assertEqual(response.status_code, 200)
        result = response.json["results"][0]
        self.assertEqual(result["title"], "long-leave-policy.pdf")
        self.assertIn("People portal", result["snippet"])
        self.assertLess(result["snippet"].index("Paid leave"), 500)

    def test_search_does_not_match_only_generic_question_words(self):
        self.register("Alex Morgan", "alex@example.com")
        uploaded = self.client.post(
            "/api/documents",
            data={
                "document": (
                    io.BytesIO(b"Please help me with your account login."),
                    "account-help.txt",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)

        response = self.client.get("/api/search?q=please+help+me+with+payroll+policy")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["results"], [])

    def test_docx_upload_extracts_searchable_text(self):
        self.register("Alex Morgan", "alex@example.com")
        response = self.client.post(
            "/api/documents",
            data={
                "document": (
                    io.BytesIO(self.text_docx("Travel expenses require manager approval.")),
                    "travel-policy.docx",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201, response.json)
        results = self.client.get("/api/search?q=travel+expenses").json["results"]
        self.assertEqual(results[0]["title"], "travel-policy.docx")
        self.assertIn("manager approval", results[0]["snippet"])

    def test_invalid_docx_upload_is_rejected_without_storing_a_document(self):
        self.register("Alex Morgan", "alex@example.com")
        response = self.client.post(
            "/api/documents",
            data={"document": (io.BytesIO(b"not a zip file"), "broken.docx")},
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("valid .docx", response.json["error"])
        with app.app.app_context():
            count = app.get_db().execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        self.assertEqual(count, 0)

    def test_uploaded_sources_can_be_deleted_with_vectors_and_products(self):
        self.register("Alex Morgan", "alex@example.com")
        csrf = self.token_from_session()
        text_upload = self.client.post(
            "/api/documents",
            data={
                "document": (
                    io.BytesIO(self.text_docx("Travel expenses require manager approval.")),
                    "travel-policy.docx",
                )
            },
            headers={"X-CSRF-Token": csrf},
            content_type="multipart/form-data",
        )
        pdf_upload = self.client.post(
            "/api/ingest/policies",
            data={
                "document": (
                    io.BytesIO(self.text_pdf("Remote work requires manager approval.")),
                    "remote-policy.pdf",
                )
            },
            headers={"X-CSRF-Token": csrf},
            content_type="multipart/form-data",
        )
        csv_upload = self.client.post(
            "/api/ingest/products",
            data={
                "document": (
                    io.BytesIO(
                        b"product_id,name,description,category,price,stock\n"
                        b"sku-9,Desk,Adjustable office desk,Furniture,90.00,2\n"
                    ),
                    "products.csv",
                )
            },
            headers={"X-CSRF-Token": csrf},
            content_type="multipart/form-data",
        )
        self.assertEqual(
            (text_upload.status_code, pdf_upload.status_code, csv_upload.status_code),
            (201, 201, 201),
        )
        sources = self.client.get("/api/knowledge/sources").json["sources"]
        self.assertEqual(len(sources), 3)
        text_source = next(source for source in sources if source["source_type"] == "text_document")
        missing_csrf = self.client.delete(
            f"/api/knowledge/sources/{text_source['source_type']}/{text_source['id']}"
        )
        self.assertEqual(missing_csrf.status_code, 400)

        for source in sources:
            deleted = self.client.delete(
                f"/api/knowledge/sources/{source['source_type']}/{source['id']}",
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(deleted.status_code, 200, deleted.json)

        with app.app.app_context():
            db = app.get_db()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ingestion_sources").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vector_chunks").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 0)
        self.assertEqual(self.client.get("/api/knowledge/sources").json["sources"], [])

    def test_delete_database_errors_log_item_context_and_sqlite_detail(self):
        self.register("Alex Morgan", "alex@example.com")
        csrf = self.token_from_session()
        chat = self.client.post(
            "/api/chat",
            json={"message": "Where is the employee handbook?"},
            headers={"X-CSRF-Token": csrf},
        )
        conversation_id = chat.json["conversation_id"]
        upload = self.client.post(
            "/api/documents",
            data={"document": (io.BytesIO(b"Travel guidance is available."), "travel.txt")},
            headers={"X-CSRF-Token": csrf},
            content_type="multipart/form-data",
        )
        self.assertEqual(upload.status_code, 201)
        text_source = next(
            source
            for source in self.client.get("/api/knowledge/sources").json["sources"]
            if source["source_type"] == "text_document"
        )
        with app.app.app_context():
            db = app.get_db()
            db.executescript(
                """
                CREATE TRIGGER fail_conversation_delete BEFORE DELETE ON conversations
                BEGIN SELECT RAISE(ABORT, 'simulated conversation delete failure'); END;
                CREATE TRIGGER fail_document_delete BEFORE DELETE ON documents
                BEGIN SELECT RAISE(ABORT, 'simulated document delete failure'); END;
                """
            )
            db.commit()
        try:
            with self.assertLogs(app.app.logger.name, level="ERROR") as conversation_log:
                conversation_response = self.client.delete(
                    f"/api/conversations/{conversation_id}",
                    headers={"X-CSRF-Token": csrf},
                )
            self.assertEqual(conversation_response.status_code, 503)
            self.assertIn(
                "simulated conversation delete failure",
                conversation_response.json["error"],
            )
            self.assertIn(
                f"conversation_id={conversation_id} user_id=",
                conversation_log.output[0],
            )
            self.assertIn("simulated conversation delete failure", conversation_log.output[0])

            with self.assertLogs(app.app.logger.name, level="ERROR") as document_log:
                document_response = self.client.delete(
                    f"/api/knowledge/sources/text_document/{text_source['id']}",
                    headers={"X-CSRF-Token": csrf},
                )
            self.assertEqual(document_response.status_code, 503)
            self.assertIn("simulated document delete failure", document_response.json["error"])
            self.assertIn(
                f"source_type=text_document source_id={text_source['id']} user_id=",
                document_log.output[0],
            )
            self.assertIn("simulated document delete failure", document_log.output[0])
        finally:
            with app.app.app_context():
                db = app.get_db()
                db.execute("DROP TRIGGER IF EXISTS fail_conversation_delete")
                db.execute("DROP TRIGGER IF EXISTS fail_document_delete")
                db.commit()

    def test_chat_uses_one_source_unless_query_requests_multiple_sources(self):
        self.register("Alex Morgan", "alex@example.com")
        token = self.token_from_session()
        documents = [
            ("leave-process.txt", b"Paid leave requests are started in the People portal."),
            ("leave-approval.txt", b"Paid leave approvals are handled by the HR team."),
        ]
        for filename, content in documents:
            response = self.client.post(
                "/api/documents",
                data={"document": (io.BytesIO(content), filename)},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
            self.assertEqual(response.status_code, 201)

        default_search = self.client.get("/api/search?q=paid+leave")
        self.assertEqual(default_search.status_code, 200)
        self.assertEqual(len(default_search.json["results"]), 1)

        default_chat = self.client.post(
            "/api/chat",
            json={"message": "paid leave"},
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(default_chat.status_code, 200)
        self.assertEqual(len(default_chat.json["sources"]), 1)
        self.assertIn("one indexed source", default_chat.json["answer"])

        comparison_chat = self.client.post(
            "/api/chat",
            json={"message": "Compare the paid leave documents"},
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(comparison_chat.status_code, 200)
        self.assertEqual(len(comparison_chat.json["sources"]), 2)
        self.assertIn("distinct sources", comparison_chat.json["answer"])

        multiple_search = self.client.get(
            "/api/search?q=use+multiple+sources+for+paid+leave"
        )
        self.assertEqual(multiple_search.status_code, 200)
        self.assertEqual(len(multiple_search.json["results"]), 2)

    def test_conversation_deletion_is_owner_scoped_and_cascades_messages(self):
        self.register("Alex Morgan", "alex@example.com")
        chat = self.client.post(
            "/api/chat",
            json={"message": "Where can I find the handbook?"},
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        self.assertEqual(chat.status_code, 200)
        conversation_id = chat.json["conversation_id"]
        with self.assertLogs(app.app.logger.name, level="WARNING") as csrf_log:
            missing_csrf = self.client.delete(f"/api/conversations/{conversation_id}")
        self.assertEqual(missing_csrf.status_code, 400)
        self.assertEqual(missing_csrf.json["error"], "Your session expired. Refresh and try again.")
        self.assertIn("method=DELETE", csrf_log.output[0])
        self.assertIn(f"/api/conversations/{conversation_id}", csrf_log.output[0])

        token = self.token_from_session()
        self.client.post("/logout", data={"csrf_token": token})
        self.register("Jamie Lee", "jamie@example.com")
        denied = self.client.delete(
            f"/api/conversations/{conversation_id}",
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        self.assertEqual(denied.status_code, 404)
        with app.app.app_context():
            messages = app.get_db().execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()[0]
        self.assertEqual(messages, 2)

        token = self.token_from_session()
        self.client.post("/logout", data={"csrf_token": token})
        login_token = self.csrf_from_page("/login")
        signed_in = self.client.post(
            "/login",
            data={
                "csrf_token": login_token,
                "email": "alex@example.com",
                "password": "safe-test-password",
            },
        )
        self.assertEqual(signed_in.status_code, 302)
        deleted = self.client.delete(
            f"/api/conversations/{conversation_id}",
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/conversations/{conversation_id}").status_code,
            404,
        )
        with app.app.app_context():
            db = app.get_db()
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM messages WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()[0],
                0,
            )

    def test_vij_ai_branding_is_used_in_auth_and_chat_pages(self):
        for path in ("/login", "/register", "/forgot-password"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"VIJ.AI", response.data)
            self.assertNotIn(b"Relay", response.data)

        self.register("Alex Morgan", "alex@example.com")
        chat = self.client.get("/vij-ai")
        self.assertIn(b"VIJ.AI", chat.data)
        self.assertNotIn(b"Relay", chat.data)
        self.assertIn(b"<title>Vij.ai</title>", chat.data)
        self.assertIn(b'href="/vij-ai"', chat.data)

    def test_chat_path_redirects_to_canonical_vij_ai_route(self):
        self.register("Alex Morgan", "alex@example.com")
        legacy = self.client.get("/chat")
        self.assertEqual(legacy.status_code, 302)
        self.assertEqual(legacy.headers["Location"], "/vij-ai")
        punctuation = self.client.get("/vij-ai.")
        self.assertEqual(punctuation.status_code, 302)
        self.assertEqual(punctuation.headers["Location"], "/vij-ai")
        canonical = self.client.get("/vij-ai")
        self.assertEqual(canonical.status_code, 200)
        root = self.client.get("/")
        self.assertEqual(root.headers["Location"], "/vij-ai")

    def test_shared_source_inventory_lists_text_pdf_and_product_sources(self):
        self.assertEqual(self.client.get("/api/knowledge/sources").status_code, 401)
        self.register("Alex Morgan", "alex@example.com")
        token = self.token_from_session()

        text_response = self.client.post(
            "/api/documents",
            data={"document": (io.BytesIO(b"Team travel policy details."), "travel.txt")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
        pdf_response = self.client.post(
            "/api/ingest/policies",
            data={"document": (io.BytesIO(self.text_pdf("Manager approval is required.")), "policy.pdf")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
        csv_response = self.client.post(
            "/api/ingest/products",
            data={
                "document": (
                    io.BytesIO(
                        b"product_id,name,description,category,price,stock\n"
                        b"sku-1,Lamp,Desk lamp,Lighting,12.00,4\n"
                    ),
                    "products.csv",
                )
            },
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
        self.assertEqual((text_response.status_code, pdf_response.status_code, csv_response.status_code), (201, 201, 201))

        response = self.client.get("/api/knowledge/sources")
        self.assertEqual(response.status_code, 200)
        sources = {source["source_type"]: source for source in response.json["sources"]}
        self.assertEqual(set(sources), {"text_document", "policy_pdf", "product_csv"})
        self.assertEqual(sources["text_document"]["title"], "travel.txt")
        self.assertEqual(sources["policy_pdf"]["item_count"], 1)
        self.assertEqual(sources["policy_pdf"]["chunk_count"], 1)
        self.assertEqual(sources["product_csv"]["item_count"], 1)
        self.assertIn(b'id="source-list"', self.client.get("/vij-ai").data)

    def test_retrieval_failure_is_explicit_and_does_not_create_chat_history(self):
        self.register("Alex Morgan", "alex@example.com")
        uploaded = self.client.post(
            "/api/ingest/policies",
            data={"document": (io.BytesIO(self.text_pdf("Paid leave needs approval.")), "policy.pdf")},
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)
        with app.app.app_context():
            db = app.get_db()
            db.execute(
                "UPDATE vector_chunks SET vector = ? WHERE source_id = ?",
                (b"bad", uploaded.json["source_id"]),
            )
            db.commit()

        with self.assertLogs(app.app.logger.name, level="ERROR"):
            response = self.client.post(
                "/api/chat",
                json={"message": "How does paid leave work?"},
                headers={"X-CSRF-Token": self.token_from_session()},
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("temporarily unavailable", response.json["error"])
        self.assertNotIn("vector", response.json["error"].lower())
        self.assertEqual(self.client.get("/api/conversations").json["conversations"], [])

        with self.assertLogs(app.app.logger.name, level="ERROR"):
            search_response = self.client.get("/api/search?q=paid+leave")
        self.assertEqual(search_response.status_code, 503)

    def test_chat_write_failure_rolls_back_new_conversation(self):
        self.register("Alex Morgan", "alex@example.com")
        with app.app.app_context():
            db = app.get_db()
            db.execute(
                """
                CREATE TRIGGER fail_message_insert BEFORE INSERT ON messages
                BEGIN SELECT RAISE(ABORT, 'simulated persistence failure'); END
                """
            )
            db.commit()
        try:
            with self.assertLogs(app.app.logger.name, level="ERROR"):
                response = self.client.post(
                    "/api/chat",
                    json={"message": "Where can I find the employee handbook?"},
                    headers={"X-CSRF-Token": self.token_from_session()},
                )
            self.assertEqual(response.status_code, 503)
            self.assertIn("could not be saved", response.json["error"])
            self.assertEqual(self.client.get("/api/conversations").json["conversations"], [])
        finally:
            with app.app.app_context():
                db = app.get_db()
                db.execute("DROP TRIGGER IF EXISTS fail_message_insert")
                db.commit()

    def test_ingestion_database_failure_returns_clear_error(self):
        self.register("Alex Morgan", "alex@example.com")
        csv_data = b"product_id,name,description,category,price,stock\nsku-1,Lamp,Desk lamp,Lighting,12.00,4\n"
        with mock.patch.object(
            app, "replace_ingestion_source", side_effect=sqlite3.OperationalError("database is locked")
        ):
            with self.assertLogs(app.app.logger.name, level="ERROR"):
                response = self.client.post(
                    "/api/ingest/products",
                    data={"document": (io.BytesIO(csv_data), "products.csv")},
                    headers={"X-CSRF-Token": self.token_from_session()},
                    content_type="multipart/form-data",
                )
        self.assertEqual(response.status_code, 503)
        self.assertIn("No changes were made", response.json["error"])

    def test_conversations_are_private_to_their_owner(self):
        self.register("Alex Morgan", "alex@example.com")
        response = self.client.post(
            "/api/chat",
            json={"message": "Where can I find the handbook?"},
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        conversation_id = response.json["conversation_id"]
        self.client.post("/logout", data={"csrf_token": self.token_from_session()})
        self.register("Jamie Lee", "jamie@example.com")

        response = self.client.get(f"/api/conversations/{conversation_id}")
        self.assertEqual(response.status_code, 404)

    def test_login_checks_credentials(self):
        self.register("Alex Morgan", "alex@example.com")
        self.client.post("/logout", data={"csrf_token": self.token_from_session()})
        token = self.csrf_from_page("/login")
        rejected = self.client.post(
            "/login",
            data={"csrf_token": token, "email": "alex@example.com", "password": "incorrect"},
        )
        self.assertEqual(rejected.status_code, 200)
        accepted = self.client.post(
            "/login",
            data={"csrf_token": token, "email": "alex@example.com", "password": "safe-test-password"},
        )
        self.assertEqual(accepted.status_code, 302)

    def test_password_reset_link_is_generic_hashed_single_use_and_updates_password(self):
        self.register("Alex Morgan", "alex@example.com")
        with mock.patch.dict(app.app.config, self.reset_mail_config()):
            token = self.csrf_from_page("/forgot-password")
            with mock.patch.object(app, "send_password_reset_email") as send_email:
                known = self.client.post(
                    "/forgot-password",
                    data={"csrf_token": token, "email": "alex@example.com"},
                )
                unknown = self.client.post(
                    "/forgot-password",
                    data={"csrf_token": token, "email": "nobody@example.com"},
                )
            self.assertEqual(known.status_code, 200)
            self.assertEqual(known.data, unknown.data)
            self.assertIn(b"If an account exists", known.data)
            send_email.assert_called_once()

            reset_url = send_email.call_args.args[1]
            reset_token = parse_qs(urlparse(reset_url).query)["token"][0]
            with app.app.app_context():
                stored = app.get_db().execute(
                    "SELECT token_hash FROM password_reset_tokens"
                ).fetchone()
            self.assertEqual(
                stored["token_hash"],
                hashlib.sha256(reset_token.encode("utf-8")).hexdigest(),
            )
            self.assertNotEqual(stored["token_hash"], reset_token)

            reset_page = self.client.get(
                f"/reset-password?token={reset_token}"
            )
            self.assertEqual(reset_page.status_code, 200)
            self.assertIn(b"Choose a new password", reset_page.data)
            updated = self.client.post(
                "/reset-password",
                data={
                    "csrf_token": self.token_from_session(),
                    "token": reset_token,
                    "password": "new-safe-password",
                },
            )
            self.assertEqual(updated.status_code, 302)
            self.assertIn("reset=1", updated.headers["Location"])
            self.assertEqual(
                self.client.get(f"/reset-password?token={reset_token}").status_code,
                400,
            )

        login_token = self.csrf_from_page("/login")
        old_password = self.client.post(
            "/login",
            data={
                "csrf_token": login_token,
                "email": "alex@example.com",
                "password": "safe-test-password",
            },
        )
        self.assertEqual(old_password.status_code, 200)
        self.assertIn(b"Email or password is incorrect", old_password.data)
        accepted = self.client.post(
            "/login",
            data={
                "csrf_token": login_token,
                "email": "alex@example.com",
                "password": "new-safe-password",
            },
        )
        self.assertEqual(accepted.status_code, 302)

    def test_expired_password_reset_link_is_rejected(self):
        self.register("Alex Morgan", "alex@example.com")
        with mock.patch.dict(app.app.config, self.reset_mail_config()):
            token = self.csrf_from_page("/forgot-password")
            with mock.patch.object(app, "send_password_reset_email") as send_email:
                self.client.post(
                    "/forgot-password",
                    data={"csrf_token": token, "email": "alex@example.com"},
                )
            reset_token = parse_qs(urlparse(send_email.call_args.args[1]).query)["token"][0]
            with app.app.app_context():
                db = app.get_db()
                db.execute(
                    "UPDATE password_reset_tokens SET expires_at = 0"
                )
                db.commit()
            response = self.client.get(f"/reset-password?token={reset_token}")
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"invalid or expired", response.data)

    def test_password_reset_email_failure_is_explicit_and_removes_token(self):
        self.register("Alex Morgan", "alex@example.com")
        with mock.patch.dict(app.app.config, self.reset_mail_config()):
            csrf = self.csrf_from_page("/forgot-password")
            with mock.patch.object(
                app, "send_password_reset_email", side_effect=OSError("SMTP unavailable")
            ):
                with self.assertLogs(app.app.logger.name, level="ERROR"):
                    response = self.client.post(
                        "/forgot-password",
                        data={"csrf_token": csrf, "email": "alex@example.com"},
                    )
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"could not send a reset email", response.data)
        with app.app.app_context():
            count = app.get_db().execute(
                "SELECT COUNT(*) FROM password_reset_tokens"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_password_reset_email_value_error_is_logged_and_removes_token(self):
        self.register("Alex Morgan", "alex@example.com")
        with mock.patch.dict(app.app.config, self.reset_mail_config()):
            csrf = self.csrf_from_page("/forgot-password")
            with mock.patch.object(
                app, "send_password_reset_email", side_effect=ValueError("Invalid email header")
            ):
                with self.assertLogs(app.app.logger.name, level="ERROR"):
                    response = self.client.post(
                        "/forgot-password",
                        data={"csrf_token": csrf, "email": "alex@example.com"},
                    )
        self.assertEqual(response.status_code, 503)
        with app.app.app_context():
            count = app.get_db().execute(
                "SELECT COUNT(*) FROM password_reset_tokens"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_password_reset_reports_missing_email_configuration(self):
        self.register("Alex Morgan", "alex@example.com")
        with mock.patch.dict(
            app.app.config,
            {
                "TESTING": False,
                "PASSWORD_RESET_DEV_MODE": False,
                "DEMO_MODE": False,
                "SMTP_HOST": "",
                "SMTP_FROM": "",
                "SMTP_USERNAME": "",
                "SMTP_PASSWORD": "",
            },
        ):
            csrf = self.csrf_from_page("/forgot-password")
            with self.assertLogs(app.app.logger.name, level="ERROR") as logged:
                response = self.client.post(
                    "/forgot-password",
                    data={"csrf_token": csrf, "email": "alex@example.com"},
                )
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"not configured", response.data)
        self.assertIn(b"SMTP_HOST", response.data)
        self.assertIn("SMTP settings are incomplete", logged.output[0])
        with app.app.app_context():
            count = app.get_db().execute(
                "SELECT COUNT(*) FROM password_reset_tokens"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_password_reset_local_dev_mode_works_without_smtp(self):
        self.register("Alex Morgan", "alex@example.com")
        with mock.patch.dict(
            app.app.config,
            {
                "TESTING": False,
                "PASSWORD_RESET_DEV_MODE": True,
                "DEMO_MODE": False,
                "PUBLIC_BASE_URL": "http://localhost:5000",
                "SMTP_HOST": "",
                "SMTP_FROM": "",
                "SMTP_USERNAME": "",
                "SMTP_PASSWORD": "",
            },
        ):
            csrf = self.csrf_from_page("/forgot-password")
            with mock.patch.object(app, "send_password_reset_email") as send_email:
                response = self.client.post(
                    "/forgot-password",
                    data={"csrf_token": csrf, "email": "alex@example.com"},
                )
            self.assertEqual(response.status_code, 200)
            send_email.assert_not_called()
            match = re.search(rb'id="dev-reset-link" href="([^"]+)"', response.data)
            self.assertIsNotNone(match)
            reset_url = match.group(1).decode()

        parsed_url = urlparse(reset_url)
        reset_token = parse_qs(parsed_url.query)["token"][0]
        reset_page = self.client.get(f"{parsed_url.path}?token={reset_token}")
        self.assertEqual(reset_page.status_code, 200)
        updated = self.client.post(
            "/reset-password",
            data={
                "csrf_token": self.token_from_session(),
                "token": reset_token,
                "password": "new-local-password",
            },
        )
        self.assertEqual(updated.status_code, 302)
        login_token = self.csrf_from_page("/login")
        signed_in = self.client.post(
            "/login",
            data={
                "csrf_token": login_token,
                "email": "alex@example.com",
                "password": "new-local-password",
            },
        )
        self.assertEqual(signed_in.status_code, 302)

    def test_password_reset_dev_mode_rejects_nonlocal_hosts(self):
        with mock.patch.dict(
            app.app.config,
            {
                "TESTING": False,
                "PASSWORD_RESET_DEV_MODE": True,
                "DEMO_MODE": False,
                "PUBLIC_BASE_URL": "http://localhost:5000",
            },
        ):
            with app.app.test_request_context(
                "/forgot-password",
                base_url="http://example.test",
                environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
            ):
                self.assertFalse(app.local_password_reset_fallback_enabled())
            with app.app.test_request_context(
                "/forgot-password",
                base_url="http://localhost:5000",
                environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
            ):
                self.assertTrue(app.local_password_reset_fallback_enabled())
            with app.app.test_request_context(
                "/forgot-password",
                base_url="http://localhost:5000",
                environ_overrides={"REMOTE_ADDR": "198.51.100.4"},
            ):
                self.assertFalse(app.local_password_reset_fallback_enabled())
            with mock.patch.dict(app.app.config, {"DEMO_MODE": True}):
                with app.app.test_request_context(
                    "/forgot-password",
                    base_url="http://localhost:5000",
                    environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
                ):
                    self.assertFalse(app.local_password_reset_fallback_enabled())

    def test_password_reset_sql_failure_is_logged_and_does_not_change_password(self):
        self.register("Alex Morgan", "alex@example.com")
        with mock.patch.dict(app.app.config, self.reset_mail_config()):
            csrf = self.csrf_from_page("/forgot-password")
            with mock.patch.object(app, "send_password_reset_email") as send_email:
                requested = self.client.post(
                    "/forgot-password",
                    data={"csrf_token": csrf, "email": "alex@example.com"},
                )
            self.assertEqual(requested.status_code, 200)
            reset_token = parse_qs(urlparse(send_email.call_args.args[1]).query)["token"][0]
            with app.app.app_context():
                db = app.get_db()
                db.execute(
                    """
                    CREATE TRIGGER fail_password_reset BEFORE UPDATE OF password_hash ON users
                    BEGIN SELECT RAISE(ABORT, 'simulated password update failure'); END
                    """
                )
                db.commit()
            try:
                with self.assertLogs(app.app.logger.name, level="ERROR") as logged:
                    response = self.client.post(
                        "/reset-password",
                        data={
                            "csrf_token": self.token_from_session(),
                            "token": reset_token,
                            "password": "new-safe-password",
                        },
                    )
                self.assertEqual(response.status_code, 503)
                self.assertIn("Password reset persistence failed", logged.output[0])
                with app.app.app_context():
                    db = app.get_db()
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM password_reset_tokens").fetchone()[0],
                        1,
                    )
                    stored_hash = db.execute(
                        "SELECT password_hash FROM users WHERE email = ?",
                        ("alex@example.com",),
                    ).fetchone()["password_hash"]
                self.assertTrue(app.check_password_hash(stored_hash, "safe-test-password"))
            finally:
                with app.app.app_context():
                    db = app.get_db()
                    db.execute("DROP TRIGGER IF EXISTS fail_password_reset")
                    db.commit()

    def test_pdf_ingestion_persists_page_cited_vectors(self):
        self.register("Alex Morgan", "alex@example.com")
        response = self.client.post(
            "/api/ingest/policies",
            data={
                "document": (
                    io.BytesIO(self.text_pdf("Paid leave requires manager approval.")),
                    "leave-policy.pdf",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual((response.json["pages"], response.json["chunks"]), (1, 1))

        with app.app.app_context():
            chunk = app.get_db().execute(
                "SELECT page_number, text, vector FROM vector_chunks WHERE source_id = ?",
                (response.json["source_id"],),
            ).fetchone()
        self.assertEqual(chunk["page_number"], 1)
        self.assertIn("Paid leave", chunk["text"])
        self.assertEqual(len(chunk["vector"]), 256 * 4)
        vector = struct.unpack("<256f", chunk["vector"])
        self.assertAlmostEqual(sum(value * value for value in vector), 1.0, places=5)

        query = "How do I request paid leave?"
        results = self.client.get("/api/search?q=how+do+i+request+paid+leave")
        self.assertEqual(results.status_code, 200)
        self.assertEqual(results.json["results"][0]["source_type"], "policy_pdf")
        self.assertEqual(results.json["results"][0]["citation"], "leave-policy.pdf, page 1")
        response = self.client.post(
            "/api/chat",
            json={"message": query},
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("leave-policy.pdf, page 1", response.json["answer"])

    def test_scanned_pdf_is_rejected_without_storing_a_source(self):
        self.register("Alex Morgan", "alex@example.com")
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        pdf = io.BytesIO()
        writer.write(pdf)

        response = self.client.post(
            "/api/ingest/policies",
            data={"document": (io.BytesIO(pdf.getvalue()), "scanned.pdf")},
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Scanned/image-only", response.json["error"])
        with app.app.app_context():
            sources = app.get_db().execute("SELECT COUNT(*) FROM ingestion_sources").fetchone()[0]
        self.assertEqual(sources, 0)

    def test_pdf_chunks_overlap_without_crossing_page_boundaries(self):
        first_page = " ".join(f"w{index}" for index in range(1000))
        chunks = app.chunk_policy_pages([(1, first_page), (2, "second page content")])

        self.assertEqual([page_number for page_number, _text in chunks], [1, 1, 2])
        first_chunk = chunks[0][1].split()
        second_chunk = chunks[1][1].split()
        self.assertEqual(first_chunk[-100:], second_chunk[:100])

    def test_product_csv_rejects_duplicate_ids_and_missing_columns(self):
        duplicate_ids = (
            "product_id,name,description,category,price,stock\n"
            "sku-1,Lamp,Desk lamp,Lighting,12.00,1\n"
            "SKU-1,Floor lamp,Standing lamp,Lighting,25.00,2\n"
        ).encode()
        with self.assertRaisesRegex(app.IngestionError, "repeats product_id"):
            app.parse_product_csv(duplicate_ids)

        missing_column = b"product_id,name,description\nsku-1,Lamp,Desk lamp\n"
        with self.assertRaisesRegex(app.IngestionError, "Missing required CSV columns"):
            app.parse_product_csv(missing_column)

    def test_ingestion_rejects_files_over_two_megabytes(self):
        self.register("Alex Morgan", "alex@example.com")
        response = self.client.post(
            "/api/ingest/products",
            data={
                "document": (
                    io.BytesIO(b"x" * (app.MAX_DOCUMENT_BYTES + 1)),
                    "products.csv",
                )
            },
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        response.request.environ["wsgi.input"].close()
        self.assertEqual(response.status_code, 413)
        self.assertIn("2 MB", response.json["error"])

    def test_product_csv_import_is_atomic_and_replaces_same_filename(self):
        self.register("Alex Morgan", "alex@example.com")
        token = self.token_from_session()
        first_csv = (
            "product_id,name,description,category,price,stock\n"
            "sku-1,Desk lamp,Adjustable reading light,Lighting,24.50,8\n"
            "sku-2,Notebook,Recycled paper notebook,Stationery,4.25,30\n"
        ).encode()

        response = self.client.post(
            "/api/ingest/products",
            data={"document": (io.BytesIO(first_csv), "products.csv")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual((response.json["products"], response.json["chunks"]), (2, 2))
        exact_results = self.client.get("/api/search?q=sku+2").json["results"]
        self.assertEqual(exact_results[0]["product_id"], "sku-2")
        self.assertTrue(exact_results[0]["exact_match"])
        with app.app.app_context():
            db = app.get_db()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vector_chunks").fetchone()[0], 2)

        invalid_csv = (
            "product_id,name,description,category,price,stock\n"
            "sku-3,Chair,Office chair,Furniture,90.00,2\n"
            "sku-4,Table,Meeting table,Furniture,not-a-price,1\n"
        ).encode()
        rejected = self.client.post(
            "/api/ingest/products",
            data={"document": (io.BytesIO(invalid_csv), "products.csv")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("row 3", rejected.json["error"])
        with app.app.app_context():
            db = app.get_db()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 2)

        replacement_csv = (
            "product_id,name,description,category,price,stock\n"
            "sku-1,Desk lamp,Updated adjustable lamp,Lighting,26.00,6\n"
        ).encode()
        replaced = self.client.post(
            "/api/ingest/products",
            data={"document": (io.BytesIO(replacement_csv), "products.csv")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
        self.assertEqual(replaced.status_code, 201)
        with app.app.app_context():
            db = app.get_db()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ingestion_sources").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 1)
            product = db.execute("SELECT name, price FROM products").fetchone()
            self.assertEqual((product["name"], product["price"]), ("Desk lamp", "26.00"))

        results = self.client.get("/api/search?q=sku+1")
        self.assertEqual(results.status_code, 200)
        self.assertEqual(results.json["results"][0]["product_id"], "sku-1")
        self.assertTrue(results.json["results"][0]["exact_match"])
        self.assertIn("product ID sku-1", results.json["results"][0]["citation"])

    def test_chat_does_not_claim_an_answer_without_retrieved_evidence(self):
        self.register("Alex Morgan", "alex@example.com")
        pdf = self.text_pdf("Paid leave requires manager approval.")
        uploaded = self.client.post(
            "/api/ingest/policies",
            data={"document": (io.BytesIO(pdf), "leave-policy.pdf")},
            headers={"X-CSRF-Token": self.token_from_session()},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)

        response = self.client.post(
            "/api/chat",
            json={"message": "What is the vacation budget for space travel?"},
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["sources"], [])
        self.assertIn("couldn’t find supporting information", response.json["answer"])

        too_short = self.client.post(
            "/api/chat",
            json={"message": "x"},
            headers={"X-CSRF-Token": self.token_from_session()},
        )
        self.assertEqual(too_short.status_code, 400)


if __name__ == "__main__":
    unittest.main()
