import io
import os
import re
import tempfile
import unittest
from pathlib import Path


DATABASE_PATH = Path(tempfile.gettempdir()) / f"relay-tests-{os.getpid()}.sqlite3"
os.environ["DATABASE_PATH"] = str(DATABASE_PATH)

import app


class EmployeeAssistantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        with app.app.app_context():
            app.init_db()

    @classmethod
    def tearDownClass(cls):
        if DATABASE_PATH.exists():
            DATABASE_PATH.unlink()

    def setUp(self):
        with app.app.app_context():
            db = app.get_db()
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

    def token_from_session(self):
        with self.client.session_transaction() as state:
            return state["csrf_token"]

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
        self.assertEqual(self.client.get("/chat").status_code, 200)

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


if __name__ == "__main__":
    unittest.main()
