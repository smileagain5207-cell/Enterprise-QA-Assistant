"use client";

import { useCallback, useEffect, useState } from "react";
import { api, formatBytes, setToken, type Conversation, type Stats, type User } from "@/lib/api";
import ChatPane from "./ChatPane";
import DocPane from "./DocPane";
import SettingsPane from "./SettingsPane";

type Props = {
  user: User;
  onLogout: () => void;
};

export default function Workspace({ user, onLogout }: Props) {
  const [view, setView] = useState<"chat" | "docs" | "settings">("chat");
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [stats, setStats] = useState<Stats | null>(null);

  const refreshConversations = useCallback(async () => {
    try {
      setConversations(await api.listConversations());
    } catch {
      /* ignore */
    }
  }, []);

  const refreshStats = useCallback(async () => {
    try {
      setStats(await api.stats());
    } catch {
      /* ignore */
    }
  }, []);

  useEffect(() => {
    refreshConversations();
    refreshStats();
  }, [refreshConversations, refreshStats]);

  async function removeConversation(id: string) {
    await api.deleteConversation(id).catch(() => null);
    if (activeId === id) setActiveId(null);
    refreshConversations();
  }

  return (
    <div className="flex h-screen">
      {/* 侧边栏 */}
      <aside className="flex w-60 shrink-0 flex-col border-r border-ink-200 bg-white">
        <div className="flex items-center gap-2 px-4 py-4">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-ink-900 text-xs font-bold text-white">
            KB
          </div>
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold text-ink-900">企业知识库</p>
            <p className="truncate text-[11px] text-ink-400">{user.display_name}</p>
          </div>
        </div>

        <div className="px-3">
          <div className="mb-2 grid grid-cols-3 gap-1 rounded-lg bg-ink-100 p-1 text-xs font-medium">
            <button
              onClick={() => setView("chat")}
              className={`rounded-md py-1.5 transition ${view === "chat" ? "bg-white text-ink-900 shadow-sm" : "text-ink-500"}`}
            >
              问答
            </button>
            <button
              onClick={() => setView("docs")}
              className={`rounded-md py-1.5 transition ${view === "docs" ? "bg-white text-ink-900 shadow-sm" : "text-ink-500"}`}
            >
              知识库
            </button>
            <button
              onClick={() => setView("settings")}
              className={`rounded-md py-1.5 transition ${view === "settings" ? "bg-white text-ink-900 shadow-sm" : "text-ink-500"}`}
            >
              设置
            </button>
          </div>

          <button
            className="btn-ghost mb-2 w-full justify-center"
            onClick={() => {
              setActiveId(null);
              setView("chat");
            }}
          >
            + 新建对话
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-3 pb-3">
          <p className="mb-1 px-1 text-[11px] font-medium uppercase tracking-wide text-ink-400">最近对话</p>
          <ul className="space-y-0.5">
            {conversations.length === 0 && (
              <li className="rounded-lg px-2 py-2 text-xs text-ink-400">暂无历史对话</li>
            )}
            {conversations.map((conv) => (
              <li key={conv.id} className="group relative">
                <button
                  onClick={() => {
                    setActiveId(conv.id);
                    setView("chat");
                  }}
                  className={`w-full truncate rounded-lg px-2 py-2 pr-7 text-left text-[13px] transition ${
                    activeId === conv.id ? "bg-ink-100 font-medium text-ink-900" : "text-ink-600 hover:bg-ink-50"
                  }`}
                  title={conv.title}
                >
                  {conv.title}
                </button>
                <button
                  onClick={() => removeConversation(conv.id)}
                  className="absolute right-1 top-1/2 hidden -translate-y-1/2 rounded p-1 text-ink-400 hover:text-red-600 group-hover:block"
                  aria-label="删除对话"
                >
                  ✕
                </button>
              </li>
            ))}
          </ul>
        </div>

        <div className="border-t border-ink-200 px-3 py-3 text-[11px] leading-5 text-ink-400">
          {stats ? (
            <>
              <div className="flex justify-between">
                <span>文档</span>
                <span className="text-ink-600">
                  {stats.documents_ready}/{stats.documents}
                </span>
              </div>
              <div className="flex justify-between">
                <span>切片</span>
                <span className="text-ink-600">{stats.chunks}</span>
              </div>
              <div className="flex justify-between">
                <span>语料</span>
                <span className="text-ink-600">{formatBytes(stats.bytes)}</span>
              </div>
              <div className="flex justify-between">
                <span>检索</span>
                <span className="text-ink-600" title={`score=${stats.score_fn}`}>
                  {stats.search_backend === "pg_search" ? "BM25" : "tsvector"} + 向量
                </span>
              </div>
              <div className="flex justify-between">
                <span>模型</span>
                <span className="max-w-[110px] truncate text-ink-600" title={stats.embedding_model}>
                  {stats.embedding_model}
                </span>
              </div>
            </>
          ) : (
            <div>加载统计…</div>
          )}
          <button
            onClick={async () => {
              // 先通知服务端登出（token_version+1 使所有旧 token 失效），失败也不阻断本地退出
              try {
                await api.logout();
              } catch {
                /* 忽略：网络异常时仍然本地退出 */
              }
              setToken(null);
              onLogout();
            }}
            className="mt-2 w-full rounded-md border border-ink-200 py-1.5 text-ink-600 hover:bg-ink-50"
          >
            退出登录
          </button>
        </div>
      </aside>

      {/* 主区域 */}
      <main className="min-w-0 flex-1 bg-ink-50">
        {view === "chat" ? (
          <ChatPane
            conversationId={activeId}
            onConversationCreated={(id) => {
              setActiveId(id);
              refreshConversations();
            }}
            onAnswered={() => {
              refreshConversations();
              refreshStats();
            }}
          />
        ) : view === "docs" ? (
          <DocPane onChanged={refreshStats} />
        ) : (
          <SettingsPane user={user} />
        )}
      </main>
    </div>
  );
}
