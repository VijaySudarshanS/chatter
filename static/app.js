const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
const conversationList = document.getElementById("conversation-list");
const welcomeState = document.getElementById("welcome-state");
const messageList = document.getElementById("message-list");
const chatForm = document.getElementById("chat-form");
const chatInput = document.getElementById("chat-input");
const searchForm = document.getElementById("search-form");
const searchInput = document.getElementById("search-input");
const searchResults = document.getElementById("search-results");
const toast = document.getElementById("toast");
let activeConversationId = null;
let toastTimer;

async function requestJson(url, options = {}) {
  const headers = { ...(options.headers || {}), "X-CSRF-Token": csrfToken };
  if (options.body && !(options.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(url, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "Something went wrong. Please try again.");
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
  avatar.textContent = role === "assistant" ? "r" : document.querySelector(".avatar").textContent;
  const body = document.createElement("div");
  body.className = "message-body";
  const label = document.createElement("p");
  label.className = "message-label";
  label.textContent = role === "assistant" ? "Relay" : "You";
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
      chip.textContent = source.title;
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
    const button = document.createElement("button");
    button.type = "button";
    button.className = `conversation-item${conversation.id === activeConversationId ? " active" : ""}`;
    button.textContent = conversation.title;
    button.title = conversation.title;
    button.addEventListener("click", () => openConversation(conversation.id, conversation.title));
    conversationList.append(button);
  });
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
      const snippet = document.createElement("p");
      snippet.textContent = result.snippet;
      const action = document.createElement("button");
      action.type = "button";
      action.className = "result-ask";
      action.textContent = "Ask about this →";
      action.addEventListener("click", () => {
        chatInput.value = `Tell me about: ${query}`;
        chatForm.requestSubmit();
      });
      card.append(title, snippet, action);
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

document.getElementById("open-upload").addEventListener("click", openUpload);
document.getElementById("open-upload-inline").addEventListener("click", openUpload);
document.getElementById("close-upload").addEventListener("click", closeUpload);
document.getElementById("cancel-upload").addEventListener("click", closeUpload);
documentFile.addEventListener("change", () => {
  fileName.textContent = documentFile.files.length ? documentFile.files[0].name : "Choose a .txt or .md file";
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
  const submitButton = uploadForm.querySelector('button[type="submit"]');
  submitButton.disabled = true;
  uploadError.textContent = "";
  try {
    const data = await requestJson("/api/documents", { method: "POST", body: formData });
    closeUpload();
    uploadForm.reset();
    fileName.textContent = "Choose a .txt or .md file";
    showToast(data.message);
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
