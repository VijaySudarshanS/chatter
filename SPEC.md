# VIJ.AI — Employee Chatbot Specification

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

The prototype accepts documents uploaded by a signed-in employee. `.txt`, `.md`, and `.docx` uploads are searched with keyword matching. Stage 1 ingests text-based PDF policies and product CSVs into local SQLite vector storage; Stage 2 connects those vectors to chat and document search. It does not connect to a company drive, fetch documents from the internet, or use a generative AI model.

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
- For local single-user development only, `LOCAL_AUTH_DISABLED=true` skips sign-in for loopback requests and assigns a local-only account. The bypass is disabled in demo mode and does not apply to non-loopback clients.

### FR-02 — Add shared knowledge documents

A signed-in employee can add a UTF-8 `.txt` or `.md` file, or a text-containing `.docx` file. Word text is extracted from the Office Open XML document body; the sanitized filename and extracted text are stored in SQLite and become searchable by all signed-in employees.

**Prototype limits:** 2 MB per document and 10 MB uncompressed `word/document.xml`; no scanned-document OCR, approval workflow, per-document permissions, or automatic import from other systems.

### FR-02a — Ingest text-based PDF policies (Stage 1)

A signed-in employee can upload a PDF up to 2 MB and 500 pages. The app extracts selectable text, preserves page numbers, and stores chunks and vectors in SQLite. Scanned/image-only pages, encrypted PDFs, OCR, approval workflows, and per-document permissions are out of scope.

**Chunking:** Up to 800 whitespace-delimited words per page chunk, with 100 words of overlap. Chunks do not cross page boundaries.

Re-uploading the same sanitized filename for the same source type replaces its previous ingestion atomically.

### FR-02b — Ingest product CSV files (Stage 1)

A signed-in employee can upload a UTF-8 CSV with the required headers `product_id`, `name`, `description`, `category`, `price`, and `stock`. The app validates the entire file before writing; if a row is invalid, the whole import is rejected. Product IDs must be unique within the file. Price must be non-negative with at most two decimal places; stock must be a non-negative integer. Imports are limited to 5,000 product rows. Re-uploading the same sanitized filename for the same source type replaces that source atomically.

Each product is stored as a relational product record and a vectorized text representation.

### FR-02c — Persist retrieval vectors (Stage 1)

When `GEMINI_API_KEY` is configured, PDF chunks and product records use normalized `gemini-embedding-001` retrieval-document embeddings. The key is loaded from the local `.env` file or process environment and is never committed. Without a key, the app uses normalized 256-dimensional deterministic hashed word and adjacent-bigram feature vectors. Both vector types are stored as float32 BLOBs in SQLite with source, chunk, and PDF page metadata. Re-uploading an existing PDF or CSV replaces its previous vectors using the currently configured provider.

Gemini embedding requests transmit PDF/CSV text during indexing and the employee's query during search to Google's Gemini API. This is disabled unless a key is configured. The app does not use a generative model to produce the chat response.

### FR-06 — Retrieve evidence from stored vectors (Stage 2)

Chat and document search query the stored PDF and product vectors. Gemini-backed sources use cosine similarity over semantic retrieval embeddings, allowing relevant matches even when query and source use different wording. Legacy/local sources use cosine similarity over deterministic lexical vectors, normally requiring similarity of at least `0.10` plus a minimum overlap of meaningful query terms; generic question words do not count as evidence. A complete match of all meaningful query terms can still qualify when a long page/chunk dilutes its cosine score. Exact product-ID matches take priority over vector similarity and may match separator differences such as `SKU-123` versus `SKU 123`.

Literal/code-like queries are detected before hybrid retrieval and use exact raw-text or trigram matching only. A literal query with no exact or sufficiently similar raw-text match returns no evidence and does not fall back to dense vector retrieval. Dense candidates are filtered by `DENSE_SCORE_THRESHOLD` before Reciprocal Rank Fusion. Answers require an RRF score above `MIN_ANSWER_SCORE` and at least two normalized non-stopword tokens of three or more characters in common, or a verified literal exact/trigram match; failed gates return no sources.

By default, retrieval returns one best-supported excerpt from one source. Excerpts are centered around matching terms rather than always taking the start of a page or document section. It returns up to eight distinct sources in document search or three in chat only when the user explicitly requests comparison or multiple documents/sources (for example, by asking to compare documents or use multiple sources). Existing `.txt`/`.md`/`.docx` keyword search remains available and is ranked alongside vector results. PDF results are deduplicated by source and page; product results by source and product ID.

Chat responses quote retrieved text only and cite the source filename plus PDF page or product ID. If retrieval finds no supported evidence, the response states that; it must not invent or infer an answer. The local feature-hashing fallback does not provide semantic synonym matching or reliable typo correction.

**Query guards:** Reject blank, punctuation-only, and fewer-than-two-searchable-character queries. Chat questions remain limited to 2,000 characters; document searches remain limited to 200 characters.

### FR-03 — Search documents

An employee can search the shared documents from the document-search panel. Results include the document title and a text excerpt.

**Prototype behavior:** Existing `.txt`, `.md`, and `.docx` content is compared using keyword overlap. PDF/CSV records are retrieved using the Stage 2 vector-ranking rules above.

### FR-04 — Ask a question in chat

An employee can ask a question in a conversation. The response uses the best matching document excerpt and shows its source title. If no section matches, the app says it could not find an answer instead of making one up.

**Prototype behavior:** Chat returns up to three quoted, cited excerpts (each truncated to 700 characters). It is retrieval-based, not a generative AI chatbot.

### FR-05 — Save and revisit chat history

The app stores each employee's questions and responses in SQLite. An employee can reopen and delete their own conversations; they cannot read or delete another employee's history. Deleting a conversation also deletes its messages.

### FR-09 — Delete a conversation

A signed-in employee can delete a conversation from the recent-conversations sidebar. Deletion requires CSRF protection and ownership verification, removes the conversation and its messages atomically, and clears the chat view if that conversation was open.

### FR-07 — View and delete shared knowledge sources (Stage 3)

A signed-in employee can see the shared text/Markdown/Word, PDF, and product CSV sources in the workspace, including their type and indexed item counts. A signed-in employee can delete a listed source; deletion removes the source and its related products, chunks, and vectors atomically. This prototype has no role system or per-source access controls.

**Failure behavior:** If retrieval or SQLite persistence fails, the affected API returns a clear service-unavailable response and logs the failure. A new conversation is not created unless retrieval succeeds; chat message writes are transactional. A failed knowledge import reports that no changes were made.

### FR-08 — Recover a forgotten password

An employee can request a password-reset link by email, then set a new password with that link. Responses do not reveal whether an email address has an account, except that the guarded local development fallback displays a reset link only for a registered account. Reset tokens are random, stored only as hashes, expire after 30 minutes, are single-use, and are rate-limited to one email per account per minute. Successful reset invalidates other outstanding reset links. Email delivery requires SMTP configuration, except in tests or when `PASSWORD_RESET_DEV_MODE=true` is explicitly enabled for a non-demo local instance. That local fallback is allowed only when both the configured public URL and current request use a loopback host and the client address is loopback; it displays the reset link on the forgot-password page. Outside that guarded mode, the app reports when email delivery is unavailable instead of displaying a token. Reset errors are logged without logging tokens or passwords, and the token is consumed only if the corresponding account password update succeeds.

## 4. Non-functional requirements

### NFR-01 — Response time

**Target from the original brief:** A question should receive a response in under 51 seconds.

This has not yet been formally load-tested against an agreed document-library size or hosting setup. A local smoke workflow completed in about 1.4 seconds, but that is not a production performance guarantee. Before sign-off, measure question-to-response latency with a representative corpus and deployment environment.

### NFR-02 — Security and privacy

- Hash account passwords and scope conversation access to the signed-in user.
- Keep Flask's secret key outside committed source code.
- Treat all uploaded documents as shared with every account in this prototype.
- Do not upload real employee or confidential company information to a public demo. When Gemini embeddings are enabled, check organizational policy before transmitting uploaded PDFs/CSVs and search queries to Google's API.
- Password reset requires a configured SMTP sender except for tests and the explicit, loopback-only local development fallback. Reset tokens are stored only as hashes; a reset link is shown in a response only in that guarded local mode.

### NFR-03 — Data and technology

- Python with Flask for the web application.
- SQLite for accounts, documents, conversations, and messages.
- No external AI API or vector database is required.
- The prototype's hosted data durability depends on the chosen host and its storage configuration.
- PDF/CSV vectors remain persisted in the existing local SQLite database; Gemini embeddings are an optional external indexing/search service.
- Retrieval and source-inventory failures are reported explicitly rather than presented as empty search results.

### NFR-04 — Interface and layout

The interface uses VIJ.AI branding, a dark purple/charcoal palette with metallic slate accents, and keeps chat and sidebar scrolling inside the viewport without horizontal overflow at normal browser zoom.

## 5. Main data records

- **User:** name, normalized email, password hash.
- **Password reset token:** user, hashed one-time token, expiration, and request time.
- **Document:** sanitized filename/title, UTF-8 text, uploader, timestamp.
- **Ingestion source:** sanitized filename, source type (`policy_pdf` or `product_csv`), uploader, timestamp.
- **Product:** CSV source, row number, product ID, name, description, category, price, stock.
- **Vector chunk:** ingestion source, chunk index, optional PDF page, text, normalized float32 vector.
- **Conversation:** owner, title, created/updated timestamps.
- **Message:** conversation, role (`user` or `assistant`), text, timestamp.

## 6. Verification and current status

The automated tests cover registration and CSRF validation, login credentials, password recovery and logged failures, text/Markdown/DOCX upload and search, grounded answers, local and mocked Gemini vector retrieval, single-source and explicit multi-source retrieval, saved history and deletion, account privacy, shared-source inventory and atomic source deletion, explicit retrieval and persistence failures, PDF extraction/page-aware vector storage and retrieval, scanned-PDF rejection, CSV schema/atomicity/replacement and product-ID retrieval, chunk overlap, and no-evidence fallback behavior. Run them with:

```powershell
python -m unittest discover -s tests -v
```

The current prototype implements the requested core feature areas. The 51-second target still needs a dedicated performance test; the current tests verify behavior, not production-scale latency.

## 7. Spec-driven development and agentic coding

The initial brief is the source specification. The requirements and acceptance checks above turn it into testable behavior; implementation changes should preserve those checks, and new behavior should add focused tests.

Spec-driven development and agentic coding describe how the project is planned and built, not runtime features of the chatbot. The deployed app itself does not contain an agent, custom coding skill, or autonomous action workflow.
