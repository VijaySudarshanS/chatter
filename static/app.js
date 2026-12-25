const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
const conversationList = document.getElementById("conversation-list");
const welcomeState = document.getElementById("welcome-state");
const messageList = document.getElementById("message-list");
const chatForm = document.getElementById("chat-form");
const chatInput = document.getElementById("chat-input");
const searchForm = document.getElementById("search-form");
const searchInput = document.getElementById("search-input");
const searchResults = document.getElementById("search-results");
const sourceList = document.getElementById("source-list");
const sourceCount = document.getElementById("source-count");
const toast = document.getElementById("toast");
let activeConversationId = null;
let toastTimer;

async function requestJson(url, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { ...(options.headers || {}), "X-CSRF-Token": csrfToken };
  if (options.body && !(options.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
  }
  let response;
  try {
    response = await fetch(url, { ...options, headers });
  } catch (error) {
    console.error("API request failed before receiving a response", { method, url, error });
    throw new Error(`Could not reach the server for ${method} ${url}: ${error.message}`);
  }

  const responseBody = await response.text();
  let data = {};
  let parseError = null;
  if (responseBody) {
    try {
      data = JSON.parse(responseBody);
    } catch (error) {
      parseError = error;
    }
  }
  if (!response.ok) {
    const message = data && typeof data === "object" && data.error
      ? data.error
      : `Request failed (${response.status} ${response.statusText}).`;
    const error = new Error(message);
    error.status = response.status;
    error.statusText = response.statusText;
    error.responseBody = responseBody;
    console.error("API request returned an error", {
      method,
      url,
      status: response.status,
      statusText: response.statusText,
      responseBody,
      message,
    });
    throw error;
  }
  if (parseError) {
    console.error("API request returned invalid JSON", {
      method,
      url,
      status: response.status,
      statusText: response.statusText,
      responseBody,
      parseError,
    });
    const error = new Error(`The server returned an invalid response (${response.status} ${response.statusText}).`);
    error.status = response.status;
    error.statusText = response.statusText;
    error.responseBody = responseBody;
    throw error;
  }
  return data;
}

function showToast(message) {
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 3200);
}

function setConversationTitle(title) {
  document.getElementById("current-title").textContent = title || "New conversation";
}

function addMessage(role, content, sources = []) {
  const article = document.createElement("article");
  article.className = `message message-${role}`;
  const avatar = document.createElement("span");
  avatar.className = role === "assistant" ? "message-avatar assistant-avatar" : "message-avatar user-avatar";
  avatar.textContent = role === "assistant" ? "V" : document.querySelector(".avatar").textContent;
  const body = document.createElement("div");
  body.className = "message-body";
  const label = document.createElement("p");
  label.className = "message-label";
  label.textContent = role === "assistant" ? "VIJ.AI" : "You";
  const text = document.createElement("p");
  text.className = "message-text";
  text.textContent = content;
  body.append(label, text);
  if (role === "assistant" && sources.length) {
    const sourceWrap = document.createElement("div");
    sourceWrap.className = "message-sources";
    const sourceLabel = document.createElement("span");
    sourceLabel.textContent = "SOURCES";
    sourceWrap.append(sourceLabel);
    sources.slice(0, 3).forEach((source) => {
      const chip = document.createElement("span");
      chip.className = "source-chip";
      chip.textContent = source.citation || source.title;
      sourceWrap.append(chip);
    });
    body.append(sourceWrap);
  }
  article.append(avatar, body);
  messageList.append(article);
  welcomeState.hidden = true;
  messageList.scrollTop = messageList.scrollHeight;
  return article;
}

function setLoading(loading) {
  const button = document.getElementById("send-button");
  button.disabled = loading;
  button.textContent = loading ? "…" : "↑";
  chatInput.disabled = loading;
}

async function refreshConversations() {
  const data = await requestJson("/api/conversations");
  conversationList.replaceChildren();
  if (!data.conversations.length) {
    const empty = document.createElement("p");
    empty.className = "history-empty";
    empty.textContent = "Your conversations will appear here.";
    conversationList.append(empty);
    return;
  }
  data.conversations.forEach((conversation) => {
    const row = document.createElement("div");
    row.className = "conversation-row";
    row.dataset.conversationId = String(conversation.id);
    const openButton = document.createElement("button");
    openButton.type = "button";
    openButton.className = `conversation-item${conversation.id === activeConversationId ? " active" : ""}`;
    openButton.textContent = conversation.title;
    openButton.title = conversation.title;
    openButton.addEventListener("click", () => openConversation(conversation.id, conversation.title));
    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.className = "conversation-delete";
    deleteButton.textContent = "×";
    deleteButton.title = "Delete conversation";
    deleteButton.setAttribute("aria-label", `Delete conversation: ${conversation.title}`);
    deleteButton.addEventListener("click", () => deleteConversation(conversation));
    row.append(openButton, deleteButton);
    conversationList.append(row);
  });
}

async function deleteConversation(conversation) {
  if (!window.confirm(`Delete “${conversation.title}”? This cannot be undone.`)) return;
  try {
    await requestJson(`/api/conversations/${conversation.id}`, { method: "DELETE" });
  } catch (error) {
    console.error("Conversation deletion failed", {
      conversationId: conversation.id,
      status: error.status,
      statusText: error.statusText,
      responseBody: error.responseBody,
      error,
    });
    showToast(error.message);
    return;
  }

  if (activeConversationId === conversation.id) startNewConversation();
  conversationList.querySelector(`[data-conversation-id="${conversation.id}"]`)?.remove();
  closeSidebar();
  try {
    await refreshConversations();
    showToast("Conversation deleted.");
  } catch (error) {
    console.error("Conversation deleted but the history refresh failed", {
      conversationId: conversation.id,
      status: error.status,
      statusText: error.statusText,
      responseBody: error.responseBody,
      error,
    });
    if (!conversationList.querySelector(".conversation-row")) {
      const empty = document.createElement("p");
      empty.className = "history-empty";
      empty.textContent = "Your conversations will appear here.";
      conversationList.replaceChildren(empty);
    }
    showToast("Conversation deleted, but chat history could not be refreshed.");
  }
}

async function refreshSources() {
  try {
    const data = await requestJson("/api/knowledge/sources");
    sourceList.replaceChildren();
    sourceCount.textContent = String(data.sources.length);
    if (!data.sources.length) {
      const empty = document.createElement("p");
      empty.className = "source-status";
      empty.textContent = "No shared sources yet. Add a document to get started.";
      sourceList.append(empty);
      return;
    }

    data.sources.forEach((source) => {
      const item = document.createElement("article");
      item.className = "source-item";
      item.dataset.sourceType = source.source_type;
      item.dataset.sourceId = String(source.id);
      const heading = document.createElement("div");
      heading.className = "source-item-heading";
      const title = document.createElement("h3");
      title.textContent = source.title;
      const deleteButton = document.createElement("button");
      deleteButton.type = "button";
      deleteButton.className = "source-delete";
      deleteButton.textContent = "Delete";
      deleteButton.setAttribute("aria-label", `Delete shared source: ${source.title}`);
      deleteButton.addEventListener("click", () => deleteKnowledgeSource(source));
      heading.append(title, deleteButton);
      const detail = document.createElement("p");
      detail.className = "source-item-detail";
      if (source.source_type === "policy_pdf") {
        detail.textContent = `PDF policy · ${source.item_count} pages · ${source.chunk_count} chunks`;
      } else if (source.source_type === "product_csv") {
        detail.textContent = `Product CSV · ${source.item_count} products`;
      } else if (source.title.toLowerCase().endsWith(".docx")) {
        detail.textContent = "Word document · keyword search";
      } else {
        detail.textContent = "Text/Markdown · keyword search";
      }
      const date = document.createElement("p");
      date.className = "source-item-date";
      date.textContent = `Added ${String(source.created_at).slice(0, 10)}`;
      item.append(heading, detail, date);
      sourceList.append(item);
    });
  } catch (error) {
    sourceList.replaceChildren();
    const message = document.createElement("p");
    message.className = "source-status source-status-error";
    message.textContent = error.message;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "source-retry";
    retry.textContent = "Try again";
    retry.addEventListener("click", refreshSources);
    sourceList.append(message, retry);
  }
}

async function deleteKnowledgeSource(source) {
  if (!window.confirm(`Delete “${source.title}” from shared knowledge? This cannot be undone.`)) return;
  try {
    await requestJson(
      `/api/knowledge/sources/${encodeURIComponent(source.source_type)}/${source.id}`,
      { method: "DELETE" },
    );
  } catch (error) {
    console.error("Knowledge source deletion failed", {
      sourceType: source.source_type,
      sourceId: source.id,
      status: error.status,
      statusText: error.statusText,
      responseBody: error.responseBody,
      error,
    });
    showToast(error.message);
    return;
  }

  sourceList.querySelector(
    `[data-source-type="${source.source_type}"][data-source-id="${source.id}"]`,
  )?.remove();
  sourceCount.textContent = String(Math.max(0, Number(sourceCount.textContent) - 1));
  showToast("Knowledge source deleted.");
  await refreshSources();
  if (searchInput.value.trim()) searchForm.requestSubmit();
}

async function openConversation(id, title) {
  try {
    const data = await requestJson(`/api/conversations/${id}`);
    activeConversationId = id;
    setConversationTitle(title);
    messageList.replaceChildren();
    data.messages.forEach((message) => addMessage(message.role, message.content));
    welcomeState.hidden = true;
    await refreshConversations();
    closeSidebar();
  } catch (error) {
    showToast(error.message);
  }
}

function startNewConversation() {
  activeConversationId = null;
  setConversationTitle("New conversation");
  messageList.replaceChildren();
  welcomeState.hidden = false;
  conversationList.querySelectorAll(".active").forEach((item) => item.classList.remove("active"));
  chatInput.focus();
}

async function sendMessage(message) {
  addMessage("user", message);
  setLoading(true);
  const loadingMessage = addMessage("assistant", "Searching your team’s documents…");
  loadingMessage.classList.add("message-loading");
  try {
    const data = await requestJson("/api/chat", {
      method: "POST",
      body: JSON.stringify({ message, conversation_id: activeConversationId }),
    });
    activeConversationId = data.conversation_id;
    loadingMessage.remove();
    addMessage("assistant", data.answer, data.sources);
    const conversations = await requestJson("/api/conversations");
    const current = conversations.conversations.find((item) => item.id === activeConversationId);
    setConversationTitle(current ? current.title : "Conversation");
    await refreshConversations();
  } catch (error) {
    loadingMessage.remove();
    addMessage("assistant", error.message);
  } finally {
    setLoading(false);
    chatInput.focus();
  }
}

chatForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const message = chatInput.value.trim();
  if (!message) return;
  chatInput.value = "";
  updateCharacterCount();
  resizeInput();
  sendMessage(message);
});

chatInput.addEventListener("input", () => {
  updateCharacterCount();
  resizeInput();
});

chatInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    chatForm.requestSubmit();
  }
});

function updateCharacterCount() {
  document.getElementById("character-count").textContent = `${chatInput.value.length} / 2000`;
}

function resizeInput() {
  chatInput.style.height = "auto";
  chatInput.style.height = `${Math.min(chatInput.scrollHeight, 140)}px`;
}

document.querySelectorAll(".suggestion-card").forEach((button) => {
  button.addEventListener("click", () => {
    chatInput.value = button.dataset.prompt;
    chatForm.requestSubmit();
  });
});

document.getElementById("new-chat").addEventListener("click", startNewConversation);

searchForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const query = searchInput.value.trim();
  if (!query) return;
  searchResults.replaceChildren();
  const loading = document.createElement("p");
  loading.className = "search-status";
  loading.textContent = "Searching…";
  searchResults.append(loading);
  try {
    const data = await requestJson(`/api/search?q=${encodeURIComponent(query)}`);
    searchResults.replaceChildren();
    if (!data.results.length) {
      const empty = document.createElement("div");
      empty.className = "empty-search";
      empty.textContent = "No matching sections found. Try a different phrase or add a document.";
      searchResults.append(empty);
      return;
    }
    data.results.forEach((result) => {
      const card = document.createElement("article");
      card.className = "result-card";
      const title = document.createElement("h3");
      title.textContent = result.title;
      const citation = document.createElement("p");
      citation.className = "result-source";
      citation.textContent = result.citation || result.title;
      const snippet = document.createElement("p");
      snippet.textContent = result.snippet;
      if (result.exact_match) {
        const matchType = document.createElement("span");
        matchType.className = "result-match";
        matchType.textContent =
          result.source_type === "product_csv"
            ? "Exact product ID"
            : result.match_type === "exact"
              ? "Exact text match"
              : "Exact match";
        citation.append(" · ", matchType);
      } else if (result.similarity !== null && result.similarity !== undefined) {
        const matchType = document.createElement("span");
        matchType.className = "result-match";
        matchType.textContent = `Dense vector match · ${Math.round(result.similarity * 100)}%`;
        citation.append(" · ", matchType);
      }
      const action = document.createElement("button");
      action.type = "button";
      action.className = "result-ask";
      action.textContent = "Ask about this →";
      action.addEventListener("click", () => {
        chatInput.value = query;
        chatForm.requestSubmit();
      });
      card.append(title, citation, snippet, action);
      searchResults.append(card);
    });
  } catch (error) {
    searchResults.replaceChildren();
    showToast(error.message);
  }
});

const uploadDialog = document.getElementById("upload-dialog");
const uploadForm = document.getElementById("upload-form");
const documentFile = document.getElementById("document-file");
const fileName = document.getElementById("file-name");
const uploadError = document.getElementById("upload-error");

function openUpload() {
  uploadError.textContent = "";
  uploadDialog.showModal();
}

function closeUpload() {
  uploadDialog.close();
}

const openUploadTop = document.getElementById("open-upload");
if (openUploadTop) openUploadTop.addEventListener("click", openUpload);
const openUploadInline = document.getElementById("open-upload-inline");
if (openUploadInline) openUploadInline.addEventListener("click", openUpload);
const closeUploadButton = document.getElementById("close-upload");
if (closeUploadButton) closeUploadButton.addEventListener("click", closeUpload);
const cancelUploadButton = document.getElementById("cancel-upload");
if (cancelUploadButton) cancelUploadButton.addEventListener("click", closeUpload);
documentFile.addEventListener("change", () => {
  fileName.textContent = documentFile.files.length
    ? documentFile.files[0].name
    : "Choose a .txt, .md, .docx, .pdf, or .csv file";
});

uploadForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = documentFile.files[0];
  if (!file) {
    uploadError.textContent = "Choose a document first.";
    return;
  }
  const formData = new FormData();
  formData.append("document", file);
  const extension = file.name.split(".").pop().toLowerCase();
  const endpoint = extension === "pdf"
    ? "/api/ingest/policies"
    : extension === "csv"
      ? "/api/ingest/products"
      : "/api/documents";
  const submitButton = uploadForm.querySelector('button[type="submit"]');
  submitButton.disabled = true;
  uploadError.textContent = "";
  try {
    const data = await requestJson(endpoint, { method: "POST", body: formData });
    closeUpload();
    uploadForm.reset();
    fileName.textContent = "Choose a .txt, .md, .docx, .pdf, or .csv file";
    showToast(data.message);
    await refreshSources();
    if (searchInput.value.trim()) searchForm.requestSubmit();
  } catch (error) {
    uploadError.textContent = error.message;
  } finally {
    submitButton.disabled = false;
  }
});

function openSidebar() {
  document.getElementById("sidebar").classList.add("sidebar-open");
  document.getElementById("sidebar-scrim").classList.add("visible");
}

function closeSidebar() {
  document.getElementById("sidebar").classList.remove("sidebar-open");
  document.getElementById("sidebar-scrim").classList.remove("visible");
}

document.getElementById("open-sidebar").addEventListener("click", openSidebar);
document.getElementById("close-sidebar").addEventListener("click", closeSidebar);
document.getElementById("sidebar-scrim").addEventListener("click", closeSidebar);

document.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    startNewConversation();
  }
});

refreshConversations().catch((error) => showToast(error.message));
refreshSources();
