"use client";

import { useState } from "react";
import { api, setToken, type User } from "@/lib/api";

type Props = {
  onAuthed: (user: User) => void;
};

export default function Login({ onAuthed }: Props) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      const data =
        mode === "login"
          ? await api.login(email.trim(), password)
          : await api.register(email.trim(), password, displayName.trim());
      setToken(data.access_token);
      onAuthed(data.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "操作失败");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-gradient-to-br from-ink-50 via-white to-blue-50 px-4">
      <div className="w-full max-w-md">
        <div className="mb-8 text-center">
          <div className="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-xl bg-ink-900 text-lg font-bold text-white">
            KB
          </div>
          <h1 className="text-2xl font-semibold tracking-tight text-ink-900">企业知识库</h1>
          <p className="mt-1 text-sm text-ink-500">BM25 关键词 + 向量语义混合检索</p>
        </div>

        <form onSubmit={submit} className="card animate-fade-in space-y-4 p-6 shadow-sm">
          <div className="flex rounded-lg bg-ink-100 p-1 text-sm">
            {(["login", "register"] as const).map((item) => (
              <button
                key={item}
                type="button"
                onClick={() => setMode(item)}
                className={`flex-1 rounded-md px-3 py-1.5 font-medium transition ${
                  mode === item ? "bg-white text-ink-900 shadow-sm" : "text-ink-500"
                }`}
              >
                {item === "login" ? "登录" : "注册"}
              </button>
            ))}
          </div>

          <label className="block">
            <span className="mb-1 block text-xs font-medium text-ink-600">邮箱</span>
            <input
              className="input"
              type="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@company.com"
              autoComplete="username"
            />
          </label>

          {mode === "register" && (
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-ink-600">姓名</span>
              <input
                className="input"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="张三"
              />
            </label>
          )}

          <label className="block">
            <span className="mb-1 block text-xs font-medium text-ink-600">密码</span>
            <input
              className="input"
              type="password"
              required
              minLength={6}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="至少 6 位"
              autoComplete={mode === "login" ? "current-password" : "new-password"}
            />
          </label>

          {error && <p className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-600">{error}</p>}

          <button type="submit" className="btn-primary w-full" disabled={loading}>
            {loading ? "处理中…" : mode === "login" ? "登录" : "注册并登录"}
          </button>

          {mode === "register" && (
            <p className="text-center text-xs text-ink-400">首个注册的账号自动成为管理员</p>
          )}
        </form>
      </div>
    </div>
  );
}
