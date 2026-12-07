# VIJ.AI — Employee knowledge assistant

A lightweight employee-support chatbot built with Python, Flask, and SQLite. Employees can create an account, recover a forgotten password by email, ask questions, search shared text/Markdown/Word documents, upload text-based PDF policies and product CSV files for local vector storage, delete shared knowledge sources, and manage their own conversation history.

See [SPEC.md](SPEC.md) for the original brief, requirements, acceptance checks, limitations, and current verification status.

## Run locally

1. Install Python 3.10 or later.
2. From this folder, create and activate a virtual environment:

   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   ```

3. Install dependencies and start the app:

   ```powershell
   pip install -r requirements.txt
   python app.py
   ```

4. Open <http://127.0.0.1:5000>, create an employee account, then visit <http://127.0.0.1:5000/vij-ai>. The prior `/chat` URL redirects to `/vij-ai`. Upload a text/Markdown/Word file, text-based PDF, or product CSV to try ingestion and retrieval.

The SQLite database is created automatically at `instance/employee_assistant.sqlite3`. Conversation records are scoped to the signed-in employee; uploaded documents and ingestion sources are shared with all employee accounts.

## Stage 1 ingestion

- Upload UTF-8, text-based PDF policy files (maximum 2 MB, 500 pages). Scanned/image-only pages are rejected; OCR is not included.
- PDF text is split per page into chunks of up to 800 whitespace-delimited words with 100 words of overlap. Page numbers are retained with each chunk.
- Product CSV files must contain `product_id`, `name`, `description`, `category`, `price`, and `stock` headers. Imports are atomic: a bad row rejects the file. Re-uploading the same sanitized filename for the same source type replaces the previous import atomically.
- Each CSV row is stored as a product record and a corresponding vector chunk. CSVs may contain up to 5,000 product rows.
- Vectors are deterministic, 256-dimensional hashed word/unigram and adjacent-bigram features, stored as SQLite BLOBs. This requires no model download or external embedding service; it is lexical feature hashing, not semantic/AI embeddings.

## Stage 2 retrieval

- Stage 2 connects stored PDF/CSV vectors to chat and document search. Existing `.txt`, `.md`, and `.docx` uploads retain their keyword-search behavior.
- Retrieval prioritizes exact product IDs, otherwise requires both at least 0.10 vector cosine similarity and a shared query term. It uses one best-supported source by default; chat and document search use multiple distinct sources only when the query explicitly asks to compare or use multiple documents/sources.
- Chat quotes retrieved source text and cites PDF page numbers or product IDs. It does not generate a paraphrased answer; if no evidence passes retrieval, it says no supported information was found. The local hashed vectors do not understand synonyms or reliably correct typos.
- Employees can delete their own conversations from the sidebar; deleting one also deletes its messages.
- Signed-in employees can delete shared sources from the source inventory; PDF/CSV deletion cascades to associated chunks, vectors, and product rows.
- The UI uses VIJ.AI branding and a dark purple/charcoal theme with metallic slate borders and panels.

## Stage 3 workspace and failure behavior

- The workspace shows an inventory of shared text/Markdown/Word, PDF, and product CSV sources, including basic indexed-item counts, with a delete action for each source. This prototype does not provide admin roles or per-source access controls.
- Search and chat report retrieval failures instead of displaying them as empty results. New conversations are created only after retrieval succeeds, and saving a chat exchange is transactional.
- If an import cannot be persisted, the app returns an explicit error and does not report a successful import.

## Configuration

- Set `SECRET_KEY` to a long, random value before deployment. If omitted, a random key is generated when the app starts, which signs out existing sessions after a restart.
- Set `COOKIE_SECURE=true` when serving the app over HTTPS.
- Set `FLASK_DEBUG=true` only for local development.
- Optionally set `DATABASE_PATH` to store the SQLite database at a different path.
- Configure password-reset email with `SMTP_HOST`, `SMTP_PORT` (default `587`), `SMTP_USE_TLS` (default `true`), `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM`. Set `PUBLIC_BASE_URL` to the app's public origin so reset links point to the correct host. Keep SMTP credentials out of source control. Without SMTP, password resets are unavailable unless the guarded local development fallback is enabled.
- For local development without SMTP, opt in with `$env:PASSWORD_RESET_DEV_MODE = "true"` before starting `python app.py`. With SMTP missing, the app displays a reset link only when `PUBLIC_BASE_URL` and the request use a loopback host and the client address is loopback. This fallback is disabled in `DEMO_MODE`; never enable it on a public deployment. Tests can exercise this flow without a mail server.

Password reset links expire after 30 minutes, are single-use, and are stored as hashes. Email-mode responses do not reveal whether an account exists; the guarded local development fallback displays a reset link only for a registered account.

## Deploy a public demo to Render

This repository includes a Render Blueprint in `render.yaml`. In Render, choose **New → Blueprint**, connect `VijaySudarshanS/chatter`, review the `chatter` web service, and apply it. Render installs the dependencies, generates a `SECRET_KEY`, enables secure cookies and the demo warning, then starts the Flask app with Gunicorn.

The free demo uses Render's ephemeral filesystem. Accounts, uploaded documents, and chat history can be lost when the service restarts or redeploys. Anyone can register, and uploaded files are shared with all accounts. Use only dummy information; do not upload real company policies or employee data. For real company use, add organization access controls and move the database to persistent storage first.

## Deploy manually to PythonAnywhere

1. Create a PythonAnywhere account and open a **Bash console**.
2. Clone the public repository and install its requirements in a Python 3.13 virtual environment:

   ```bash
   cd ~
   git clone https://github.com/VijaySudarshanS/chatter.git
   cd chatter
   mkvirtualenv --python=/usr/bin/python3.13 chatter-env
   pip install -r requirements.txt
   ```

3. In **Web → Add a new web app**, choose **Manual configuration** and Python 3.13. In the **Virtualenv** section, enter `chatter-env`.
4. Open the WSGI configuration file linked near the top of the Web tab. Add this to its Flask configuration section, replacing `YOUR_USERNAME` and the secret placeholder:

   ```python
   import os
   import sys

   project_home = "/home/YOUR_USERNAME/chatter"
   if project_home not in sys.path:
       sys.path.insert(0, project_home)

   os.environ["SECRET_KEY"] = "replace-with-a-random-secret"
   os.environ["COOKIE_SECURE"] = "true"
   os.environ["DEMO_MODE"] = "true"
   os.environ["DATABASE_PATH"] = os.path.join(
       project_home, "instance", "employee_assistant.sqlite3"
   )

   from app import app as application
   ```

   Generate a secret in the Bash console with `python -c "import secrets; print(secrets.token_hex(32))"`. Keep it in the PythonAnywhere WSGI configuration; do not commit it to GitHub.
5. Click **Reload** in the Web tab, then open the PythonAnywhere web-app URL. Create an account and upload dummy documents to try the demo.

PythonAnywhere serves Flask through its WSGI configuration, so do not run `python app.py` as the hosted web process. This demo permits public self-registration and shares uploaded files between accounts; use sample data only.

## Notes

- Answers are grounded in uploaded text. Text/Markdown/Word uses keyword search; PDFs/products use local lexical vectors. No external AI service receives employee questions or documents.
- Uploads are limited to 2 MB. Text/Markdown and CSV must be UTF-8; `.docx` documents are parsed locally; PDFs must contain selectable text.
- The default development server is not intended for production. Use a production WSGI server and add organization-specific access controls before deploying sensitive policies.

## Run tests

```powershell
python -m unittest discover -s tests -v
```
