# Relay — Employee knowledge assistant

A lightweight employee-support chatbot built with Python, Flask, and SQLite. Employees can create an account, ask questions, search shared documents, upload text or Markdown knowledge files, and return to previous conversations.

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

- Answers are grounded in matching document sections. This starter version uses local keyword search and does not send employee questions or documents to an external AI service.
- Only UTF-8 `.txt` and `.md` files up to 2 MB are accepted.
- The default development server is not intended for production. Use a production WSGI server and add organization-specific access controls before deploying sensitive policies.

## Run tests

```powershell
python -m unittest discover -s tests -v
```
