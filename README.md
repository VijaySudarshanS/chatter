# Relay — Employee knowledge assistant

A lightweight employee-support chatbot built with Python, Flask, and SQLite. Employees can create an account, ask questions, search shared documents, upload text or Markdown knowledge files, and return to previous conversations.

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

4. Open <http://127.0.0.1:5000>, create an employee account, then upload an approved `.txt` or `.md` document to try document search and chat.

The SQLite database is created automatically at `instance/employee_assistant.sqlite3`. Conversation records are scoped to the signed-in employee; uploaded documents are shared with all employee accounts.

## Configuration

- Set `SECRET_KEY` to a long, random value before deployment. If omitted, a random key is generated when the app starts, which signs out existing sessions after a restart.
- Set `COOKIE_SECURE=true` when serving the app over HTTPS.
- Set `FLASK_DEBUG=true` only for local development.
- Optionally set `DATABASE_PATH` to store the SQLite database at a different path.

## Deploy a public demo to Render

This repository includes a Render Blueprint in `render.yaml`. In Render, choose **New → Blueprint**, connect `VijaySudarshanS/chatter`, review the `chatter` web service, and apply it. Render installs the dependencies, generates a `SECRET_KEY`, enables secure cookies and the demo warning, then starts the Flask app with Gunicorn.

The free demo uses Render's ephemeral filesystem. Accounts, uploaded documents, and chat history can be lost when the service restarts or redeploys. Anyone can register, and uploaded files are shared with all accounts. Use only dummy information; do not upload real company policies or employee data. For real company use, add organization access controls and move the database to persistent storage first.

## Notes

- Answers are grounded in matching document sections. This starter version uses local keyword search and does not send employee questions or documents to an external AI service.
- Only UTF-8 `.txt` and `.md` files up to 2 MB are accepted.
- The default development server is not intended for production. Use a production WSGI server and add organization-specific access controls before deploying sensitive policies.

## Run tests

```powershell
python -m unittest discover -s tests -v
```
