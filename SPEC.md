# Relay — Employee Chatbot Specification

**Status:** Prototype specification  
**Project goal:** Help employees find answers to workplace questions using shared company documents.

## 1. Original project brief

- **Project:** Chatbot built using Python
- **Goal:** Answer employees' questions
- **Users:** Employees
- **Features:** Login, chat, document search, chat history
- **Technology:** Python and SQL
- **Response-time constraint:** Under 51 seconds

## 2. Scope and assumptions

The prototype accepts documents uploaded by a signed-in employee. It searches their text and returns a relevant excerpt with the document title. It does not connect to a company drive, fetch documents from the internet, or use a generative AI model.

For the prototype, all registered accounts share uploaded documents, while each account can access only its own conversations. Account registration is open and does not verify company email domains. Therefore, a public deployment is for dummy data only.

## 3. Functional requirements

### FR-01 — Employee account and login

An employee can register with a name, email, and password, then sign in and sign out.

**Acceptance checks**

- A valid registration creates an account and signs the employee in.
- Passwords are stored as hashes, not plaintext.
- A duplicate email or invalid credentials are rejected with an error.
- Unauthenticated users cannot access chat or document APIs.
- State-changing requests require a valid CSRF token.

### FR-02 — Add shared knowledge documents

A signed-in employee can add a UTF-8 `.txt` or `.md` file. The document title and text are stored in SQLite and become searchable by all signed-in employees.

**Prototype limits:** 2 MB per document; no PDF or Word parsing, approval workflow, per-document permissions, or automatic import from other systems.

### FR-03 — Search documents

An employee can search the shared documents from the document-search panel. Results include the document title and a text excerpt.

**Prototype behavior:** Text is split into paragraphs and chunks, normalized to lowercase, and compared using keyword overlap. Exact phrase matches receive an additional score. The search API returns up to eight matching sections.

### FR-04 — Ask a question in chat

An employee can ask a question in a conversation. The response uses the best matching document excerpt and shows its source title. If no section matches, the app says it could not find an answer instead of making one up.

**Prototype behavior:** Chat searches the same local document collection and returns the best match, truncated to 700 characters. It is retrieval-based, not a generative AI chatbot.

### FR-05 — Save and revisit chat history

The app stores each employee's questions and responses in SQLite. An employee can reopen their own conversations; they cannot read another employee's history.

## 4. Non-functional requirements

### NFR-01 — Response time

**Target from the original brief:** A question should receive a response in under 51 seconds.

This has not yet been formally load-tested against an agreed document-library size or hosting setup. A local smoke workflow completed in about 1.4 seconds, but that is not a production performance guarantee. Before sign-off, measure question-to-response latency with a representative corpus and deployment environment.

### NFR-02 — Security and privacy

- Hash account passwords and scope conversation access to the signed-in user.
- Keep Flask's secret key outside committed source code.
- Treat all uploaded documents as shared with every account in this prototype.
- Do not upload real employee or confidential company information to a public demo.

### NFR-03 — Data and technology

- Python with Flask for the web application.
- SQLite for accounts, documents, conversations, and messages.
- No external AI API or vector database is required.
- The prototype's hosted data durability depends on the chosen host and its storage configuration.

## 5. Main data records

- **User:** name, normalized email, password hash.
- **Document:** sanitized filename/title, UTF-8 text, uploader, timestamp.
- **Conversation:** owner, title, created/updated timestamps.
- **Message:** conversation, role (`user` or `assistant`), text, timestamp.

## 6. Verification and current status

The automated tests cover registration and CSRF validation, login credentials, document upload/search, answers grounded in uploaded text, saved message history, and conversation privacy between accounts. Run them with:

```powershell
python -m unittest discover -s tests -v
```

The current prototype implements the requested core feature areas. The 51-second target still needs a dedicated performance test; the current tests verify behavior, not production-scale latency.

## 7. Spec-driven development and agentic coding

The initial brief is the source specification. The requirements and acceptance checks above turn it into testable behavior; implementation changes should preserve those checks, and new behavior should add focused tests.

Spec-driven development and agentic coding describe how the project is planned and built, not runtime features of the chatbot. The deployed app itself does not contain an agent, custom coding skill, or autonomous action workflow.
