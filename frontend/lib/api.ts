const API_BASE = process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8000";
const TOKEN_KEY = "kb_token";

export type User = {
  id: string;
  email: string;
  display_name: string;
  role: string;
  department?: string;
};

export type Doc = {
  id: string;
  filename: string;
  ext: string;
  size_bytes: number;
  status: "queued" | "parsing" | "chunking" | "embedding" | "ready" | "failed";
  stage: string;
  progress: number;
  error: string | null;
  page_count: number;
  char_count: number;
  chunk_count: number;
  parser: string | null;
  department?: string;
  classification?: number;
  uploader?: string;
  can_manage?: boolean;
  created_at: string;
  updated_at: string;
};

export type Citation = {
  index: number;
  chunk_id: number;
  doc_id: string;
  filename: string;
  heading: string;
  location: string;
  snippet: string;
  bm25_rank: number | null;
  vector_rank: number | null;
  rrf: number;
};

export type ChatMessage = {
  id?: number | string;
  role: "user" | "assistant";
  content: string;
  citations?: Citation[];
};

export type Conversation = {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
};

export type Stats = {
  documents: number;
  documents_ready: number;
  documents_failed: number;
  documents_pending: number;
  chunks: number;
  chars: number;
  bytes: number;
  users: number;
  search_backend: string;
  score_fn: string;
  embedding_provider: string;
  embedding_model: string;
  embedding_dim: number;
  llm_model: string;
  rerank_enabled: boolean;
};

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null) {
  if (typeof window === "undefined") return;
  if (token) window.localStorage.setItem(TOKEN_KEY, token);
  else window.localStorage.removeItem(TOKEN_KEY);
}

class ApiError extends Error {}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getToken();
  const headers = new Headers(init.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body && !(init.body instanceof FormData)) {
    headers.set("Content-Type", "application/json");
  }

  const resp = await fetch(`${API_BASE}${path}`, { ...init, headers });
  if (!resp.ok) {
    let detail = `请求失败（${resp.status}）`;
    try {
      const data = await resp.json();
      if (typeof data?.detail === "string") detail = data.detail;
      else if (Array.isArray(data?.detail)) detail = data.detail.map((d: any) => d.msg).join("；");
    } catch {
      /* ignore */
    }
    throw new ApiError(detail);
  }
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

export const api = {
  login: (email: string, password: string) =>
    request<{ access_token: string; user: User }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),

  register: (email: string, password: string, display_name: string) =>
    request<{ access_token: string; user: User }>("/api/auth/register", {
      method: "POST",
      body: JSON.stringify({ email, password, display_name }),
    }),

  me: () => request<User>("/api/auth/me"),

  changePassword: (old_password: string, new_password: string) =>
    request<{ ok: boolean; access_token: string; user: User }>("/api/auth/change-password", {
      method: "POST",
      body: JSON.stringify({ old_password, new_password }),
    }),

  logout: () => request<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),

  sendFeedback: (payload: {
    message_id?: number;
    conversation_id?: string;
    rating: 1 | -1;
    comment?: string;
    citation_ok?: boolean;
  }) => request<{ ok: boolean; id: number }>("/api/feedback", { method: "POST", body: JSON.stringify(payload) }),

  listDocuments: (keyword = "") =>
    request<Doc[]>(`/api/documents${keyword ? `?keyword=${encodeURIComponent(keyword)}` : ""}`),

  uploadFiles: (files: File[], opts?: { classification?: number; department?: string }) => {
    const form = new FormData();
    files.forEach((f) => form.append("files", f, f.name));
    if (opts?.classification != null) form.append("classification", String(opts.classification));
    if (opts?.department) form.append("department", opts.department);
    return request<{ results: { filename: string; ok: boolean; duplicate?: boolean; doc_id?: string; message: string }[] }>(
      "/api/documents",
      { method: "POST", body: form },
    );
  },

  deleteDocument: (id: string) => request<{ ok: boolean }>(`/api/documents/${id}`, { method: "DELETE" }),

  reindexDocument: (id: string) =>
    request<{ ok: boolean }>(`/api/documents/${id}/reindex`, { method: "POST" }),

  getChunks: (id: string, page = 1, pageSize = 20) =>
    request<{
      total: number;
      items: { id: number; seq: number; heading: string; content: string; page_from: number | null }[];
    }>(`/api/documents/${id}/chunks?page=${page}&page_size=${pageSize}`),

  stats: () => request<Stats>("/api/stats"),

  listConversations: () => request<Conversation[]>("/api/conversations"),

  getConversation: (id: string) =>
    request<{ id: string; title: string; messages: ChatMessage[] }>(`/api/conversations/${id}`),

  deleteConversation: (id: string) =>
    request<{ ok: boolean }>(`/api/conversations/${id}`, { method: "DELETE" }),
};

export type StreamEvent =
  | { type: "meta"; conversation_id: string }
  | { type: "citations"; items: Citation[] }
  | { type: "token"; t: string }
  | { type: "done"; conversation_id: string }
  | { type: "error"; message: string };

/** POST /api/chat 并以 SSE 方式消费流式回答 */
export async function streamChat(
  question: string,
  conversationId: string | null,
  onEvent: (evt: StreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const token = getToken();
  const resp = await fetch(`${API_BASE}/api/chat`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({ question, conversation_id: conversationId }),
    signal,
  });

  if (!resp.ok || !resp.body) {
    let detail = `请求失败（${resp.status}）`;
    try {
      const data = await resp.json();
      if (typeof data?.detail === "string") detail = data.detail;
    } catch {
      /* ignore */
    }
    onEvent({ type: "error", message: detail });
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let sepIndex = buffer.indexOf("\n\n");
    while (sepIndex >= 0) {
      const raw = buffer.slice(0, sepIndex);
      buffer = buffer.slice(sepIndex + 2);
      sepIndex = buffer.indexOf("\n\n");

      let eventName = "message";
      const dataLines: string[] = [];
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) eventName = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (!dataLines.length) continue;

      let payload: any;
      try {
        payload = JSON.parse(dataLines.join("\n"));
      } catch {
        continue;
      }

      if (eventName === "meta") onEvent({ type: "meta", conversation_id: payload.conversation_id });
      else if (eventName === "citations") onEvent({ type: "citations", items: payload.items ?? [] });
      else if (eventName === "token") onEvent({ type: "token", t: payload.t ?? "" });
      else if (eventName === "done") onEvent({ type: "done", conversation_id: payload.conversation_id });
      else if (eventName === "error") onEvent({ type: "error", message: payload.message ?? "未知错误" });
    }
  }
}

export function formatBytes(bytes: number): string {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  const i = Math.floor(Math.log(bytes) / Math.log(1024));
  return `${(bytes / Math.pow(1024, i)).toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}
