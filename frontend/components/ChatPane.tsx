"use client";

import { useEffect, useRef, useState } from "react";
import { api, streamChat, type ChatMessage, type Citation, type ToolTrace } from "@/lib/api";
import Markdown from "./Markdown";

type Props = {
  conversationId: string | null;
  onConversationCreated: (id: string) => void;
  onAnswered: () => void;
};

const SUGGESTIONS = [
  "报销流程是什么样的？",
  "新员工入职需要准备哪些材料？",
  "差旅住宿标准是多少？",
  "产品保修政策如何规定？",
];

export default function ChatPane({ conversationId, onConversationCreated, onAnswered }: Props) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState("");
  const [activeCitation, setActiveCitation] = useState<Citation | null>(null);
  // 工具链路的告警（上游不支持 tools / 轮次用尽），不当作错误弹红字
  const [notice, setNotice] = useState("");
  // 反馈状态：key = 消息 id（无 id 的历史/新消息用序号）
  const [feedback, setFeedback] = useState<Record<string, 1 | -1>>({});
  const [commentFor, setCommentFor] = useState<string | null>(null);
  const [comment, setComment] = useState("");

  async function sendFeedback(
    key: string,
    messageId: number | string | undefined,
    rating: 1 | -1,
    text = "",
  ) {
    setFeedback((prev) => ({ ...prev, [key]: rating }));
    try {
      await api.sendFeedback({
        message_id: typeof messageId === "number" ? messageId : undefined,
        conversation_id: conversationId ?? undefined,
        rating,
        comment: text,
      });
    } catch {
      // 提交失败就回退状态，不让用户以为已生效
      setFeedback((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
  }

  const abortRef = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  // 记录「本组件自己刚创建」的会话：此时本地已有 user + assistant 两条消息，
  // 不能再从服务端拉一遍（服务端只存了 user，拉回来会把 assistant 占位符抹掉，
  // 后续 token 就会追加到最后一条 user 消息上——首个提问的回答与问题混在一起）。
  const ownConversationRef = useRef<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setActiveCitation(null);
    setError("");
    if (!conversationId) {
      setMessages([]);
      return;
    }
    if (ownConversationRef.current === conversationId) {
      return;                       // 自己刚建的会话，保留本地消息
    }
    api
      .getConversation(conversationId)
      .then((data) => {
        if (cancelled) return;
        setMessages(
          data.messages.map((m) => ({ ...m, citations: (m.citations as Citation[]) ?? [] })),
        );
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "加载会话失败");
      });
    return () => {
      cancelled = true;
    };
  }, [conversationId]);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages]);

  function patchLast(updater: (msg: ChatMessage) => ChatMessage) {
    setMessages((prev) => {
      if (!prev.length) return prev;
      const next = [...prev];
      const last = next[next.length - 1];
      // 只有最后一条是 assistant 才追加内容：否则会把回答写进用户提问里
      // （曾因为加载会话时把占位符冲掉，导致首个回答直接接在问题上）
      if (last.role !== "assistant") return prev;
      next[next.length - 1] = updater(last);
      return next;
    });
  }

  async function send(text?: string) {
    const question = (text ?? input).trim();
    if (!question || streaming) return;

    setInput("");
    setError("");
    setActiveCitation(null);
    setMessages((prev) => [
      ...prev,
      { role: "user", content: question },
      { role: "assistant", content: "", citations: [], tools: [] },
    ]);
    setStreaming(true);
    setNotice("");

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      await streamChat(
        question,
        conversationId,
        (evt) => {
          switch (evt.type) {
            case "meta": {
              const convId = evt.conversation_id;
              if (!conversationId) {
                ownConversationRef.current = convId;
                onConversationCreated(convId);
              }
              break;
            }
            case "citations": {
              const items = evt.items;
              patchLast((msg) => ({ ...msg, citations: items }));
              break;
            }
            case "token": {
              const piece = evt.t;
              patchLast((msg) => ({ ...msg, content: msg.content + piece }));
              break;
            }
            case "tool_start": {
              const name = evt.name;
              patchLast((msg) => ({
                ...msg,
                tools: [...(msg.tools ?? []), { name, pending: true }],
              }));
              break;
            }
            case "tool_result": {
              const step: ToolTrace = {
                name: evt.name,
                path: evt.path,
                duration_ms: evt.duration_ms,
                ok: evt.ok,
                value: evt.value,
                stdout: evt.stdout,
                error: evt.error,
              };
              // 用结果填掉最近一条待定项；没有待定项（比如服务重启）则直接追加
              patchLast((msg) => {
                const list = [...(msg.tools ?? [])];
                const idx = list.map((t) => !!t.pending).lastIndexOf(true);
                if (idx >= 0) list[idx] = step;
                else list.push(step);
                return { ...msg, tools: list };
              });
              break;
            }
            case "warnings": {
              if (evt.message) setNotice(evt.message);
              break;
            }
            case "error":
              setError(evt.message);
              break;
            default:
              break;
          }
        },
        controller.signal,
      );
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") {
        setError(err instanceof Error ? err.message : "问答失败");
      }
    } finally {
      setStreaming(false);
      abortRef.current = null;
      onAnswered();
    }
  }

  function stop() {
    abortRef.current?.abort();
    setStreaming(false);
  }

  return (
    <div className="flex h-full">
      <div className="flex min-w-0 flex-1 flex-col">
        <div ref={scrollRef} className="flex-1 overflow-y-auto px-4 py-6 sm:px-8">
          {messages.length === 0 ? (
            <div className="mx-auto max-w-2xl pt-16 text-center">
              <h2 className="text-2xl font-semibold text-ink-900">问点什么？</h2>
              <p className="mt-2 text-sm text-ink-500">
                回答只依据知识库里的文档，并给出可点击的引用来源。
              </p>
              <div className="mt-8 grid gap-2 sm:grid-cols-2">
                {SUGGESTIONS.map((item) => (
                  <button
                    key={item}
                    onClick={() => send(item)}
                    className="card px-4 py-3 text-left text-sm text-ink-700 transition hover:border-ink-300 hover:bg-white"
                  >
                    {item}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="mx-auto max-w-3xl space-y-5">
              {messages.map((msg, idx) => (
                <div key={msg.id ?? idx} className={msg.role === "user" ? "flex justify-end" : ""}>
                  {msg.role === "user" ? (
                    <div className="max-w-[85%] whitespace-pre-wrap rounded-2xl rounded-br-sm bg-ink-900 px-4 py-2.5 text-[15px] leading-7 text-white">
                      {msg.content}
                    </div>
                  ) : (
                    <div className="flex gap-3">
                      <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-blue-600 text-xs font-bold text-white">
                        AI
                      </div>
                      <div className="min-w-0 flex-1">
                        {!!msg.tools?.length && <ToolTraceList tools={msg.tools} />}
                        <div className="card px-4 py-3">
                          {msg.content ? (
                            <Markdown
                              text={msg.content}
                              onCite={(i) =>
                                setActiveCitation(
                                  msg.citations?.find((c) => c.index === i) ?? null,
                                )
                              }
                            />
                          ) : (
                            <span className="inline-flex items-center gap-1 text-sm text-ink-400">
                              检索中<span className="animate-blink">…</span>
                            </span>
                          )}
                        </div>

                        {!!msg.citations?.length && (
                          <div className="mt-2 flex flex-wrap gap-1.5">
                            {msg.citations.map((cite) => (
                              <button
                                key={`${cite.chunk_id}-${cite.index}`}
                                onClick={() => setActiveCitation(cite)}
                                className="chip border border-ink-200 bg-white text-ink-600 transition hover:border-blue-300 hover:text-blue-600"
                                title={cite.snippet}
                              >
                                <span className="font-semibold text-blue-600">{cite.index}</span>
                                <span className="max-w-[180px] truncate">{cite.filename}</span>
                                {cite.location && <span className="text-ink-400">{cite.location}</span>}
                              </button>
                            ))}
                          </div>
                        )}

                        {/* 反馈：只有已经产出内容的消息才显示 */}
                        {!!msg.content && !streaming && (
                          <div className="mt-1.5 flex items-center gap-1 text-[11px] text-ink-400">
                            {(() => {
                              const key = String(msg.id ?? `idx-${idx}`);
                              const picked = feedback[key];
                              return (
                                <>
                                  <button
                                    onClick={() => sendFeedback(key, msg.id, 1)}
                                    className={`rounded px-1.5 py-0.5 transition hover:bg-ink-100 ${
                                      picked === 1 ? "text-emerald-600" : ""
                                    }`}
                                    title="这个回答有用"
                                  >
                                    👍 有用
                                  </button>
                                  <button
                                    onClick={() => {
                                      setCommentFor(commentFor === key ? null : key);
                                      setComment("");
                                    }}
                                    className={`rounded px-1.5 py-0.5 transition hover:bg-ink-100 ${
                                      picked === -1 ? "text-red-600" : ""
                                    }`}
                                    title="这个回答没用"
                                  >
                                    👎 没用
                                  </button>
                                  {picked && <span className="ml-1">已记录，谢谢反馈</span>}
                                </>
                              );
                            })()}
                          </div>
                        )}

                        {commentFor === String(msg.id ?? `idx-${idx}`) && (
                          <div className="mt-1.5 flex gap-2">
                            <input
                              className="input flex-1 text-xs"
                              placeholder="哪里不对？（选填，例如：引用不相关 / 答非所问）"
                              value={comment}
                              onChange={(e) => setComment(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === "Enter") {
                                  sendFeedback(String(msg.id ?? `idx-${idx}`), msg.id, -1, comment);
                                  setCommentFor(null);
                                }
                              }}
                            />
                            <button
                              className="btn-ghost text-xs"
                              onClick={() => {
                                sendFeedback(String(msg.id ?? `idx-${idx}`), msg.id, -1, comment);
                                setCommentFor(null);
                              }}
                            >
                              提交
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              ))}

              {notice && (
                <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
                  {notice}
                </div>
              )}
              {error && (
                <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
                  {error}
                </div>
              )}
            </div>
          )}
        </div>

        <div className="border-t border-ink-200 bg-white px-4 py-3 sm:px-8">
          <div className="mx-auto max-w-3xl">
            <div className="flex items-end gap-2 rounded-xl border border-ink-200 bg-white p-2 focus-within:border-ink-400">
              <textarea
                className="max-h-40 min-h-[40px] flex-1 resize-none bg-transparent px-2 py-1.5 text-[15px] outline-none placeholder:text-ink-400"
                placeholder="输入问题，Enter 发送，Shift+Enter 换行"
                rows={1}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    send();
                  }
                }}
              />
              {streaming ? (
                <button className="btn-ghost" onClick={stop}>
                  停止
                </button>
              ) : (
                <button className="btn-primary" onClick={() => send()} disabled={!input.trim()}>
                  发送
                </button>
              )}
            </div>
            <p className="mt-1.5 text-center text-[11px] text-ink-400">
              答案由 AI 依据知识库文档生成，请核对引用原文
            </p>
          </div>
        </div>
      </div>

      {activeCitation && (
        <aside className="hidden w-80 shrink-0 overflow-y-auto border-l border-ink-200 bg-white p-4 lg:block">
          <div className="mb-3 flex items-start justify-between gap-2">
            <div>
              <p className="text-xs font-medium text-blue-600">引用 {activeCitation.index}</p>
              <p className="mt-0.5 break-all text-sm font-semibold text-ink-900">
                {activeCitation.filename}
              </p>
            </div>
            <button
              onClick={() => setActiveCitation(null)}
              className="rounded p-1 text-ink-400 hover:bg-ink-100"
              aria-label="关闭"
            >
              ✕
            </button>
          </div>

          <dl className="mb-3 space-y-1 text-xs text-ink-500">
            {activeCitation.heading && (
              <div className="flex gap-2">
                <dt className="shrink-0">章节</dt>
                <dd className="truncate text-ink-700">{activeCitation.heading}</dd>
              </div>
            )}
            {activeCitation.location && (
              <div className="flex gap-2">
                <dt className="shrink-0">位置</dt>
                <dd className="text-ink-700">{activeCitation.location}</dd>
              </div>
            )}
            <div className="flex gap-2">
              <dt className="shrink-0">命中</dt>
              <dd className="text-ink-700">
                {activeCitation.bm25_rank ? `关键词 #${activeCitation.bm25_rank}` : "关键词 未命中"}
                {activeCitation.vector_rank
                  ? ` · 语义 #${activeCitation.vector_rank}`
                  : " · 语义 未命中"}
              </dd>
            </div>
          </dl>

          <p className="whitespace-pre-wrap rounded-lg bg-ink-50 p-3 text-xs leading-6 text-ink-700">
            {activeCitation.snippet}
          </p>
          <p className="mt-2 text-[11px] text-ink-400">仅展示前 300 字，完整内容可在知识库中查看</p>
        </aside>
      )}
    </div>
  );
}

/**
 * 工具调用轨迹。
 *
 * 不把「计算结果」当装饰：它是用户判断这个数字能不能信的依据，
 * 所以要写清走了哪条路径（expr = 进程内算术，sandbox = 隔离容器）、耗时、成败。
 */
function ToolTraceList({ tools }: { tools: ToolTrace[] }) {
  return (
    <div className="mb-2 space-y-1">
      {tools.map((tool, i) => {
        const label = tool.pending
          ? "正在计算"
          : tool.ok === false
            ? "计算未完成"
            : "已计算";
        const badge =
          tool.path === "expr" ? "进程内" : tool.path === "sandbox" ? "隔离容器" : tool.path ?? "";
        const resultText = tool.pending
          ? ""
          : tool.error ||
            (tool.value !== undefined && tool.value !== null
              ? String(tool.value)
              : (tool.stdout ?? "").trim().slice(0, 160));
        return (
          <div
            key={`${tool.name}-${i}`}
            className={`flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border px-2.5 py-1.5 text-xs ${
              tool.pending
                ? "border-ink-200 bg-ink-50 text-ink-500"
                : tool.ok === false
                  ? "border-amber-200 bg-amber-50 text-amber-800"
                  : "border-emerald-200 bg-emerald-50 text-emerald-800"
            }`}
          >
            <span className="font-medium">
              {tool.pending ? `${label}` : `${label} · ${tool.name}`}
              {tool.pending && <span className="animate-blink">…</span>}
            </span>
            {!!badge && !tool.pending && <span className="text-ink-400">{badge}</span>}
            {!!tool.duration_ms && !tool.pending && (
              <span className="text-ink-400">{tool.duration_ms}ms</span>
            )}
            {!!resultText && (
              <code className="max-w-full truncate rounded bg-white/70 px-1.5 py-0.5 text-[11px] text-ink-700">
                {resultText}
              </code>
            )}
          </div>
        );
      })}
    </div>
  );
}
