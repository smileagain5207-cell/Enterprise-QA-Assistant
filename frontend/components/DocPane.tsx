"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, formatBytes, type Doc } from "@/lib/api";

type Props = {
  onChanged: () => void;
};

const STATUS_LABEL: Record<Doc["status"], string> = {
  queued: "排队中",
  parsing: "解析中",
  chunking: "切分中",
  embedding: "向量化",
  ready: "已就绪",
  failed: "失败",
};

const STATUS_STYLE: Record<Doc["status"], string> = {
  queued: "bg-ink-100 text-ink-600",
  parsing: "bg-amber-50 text-amber-700",
  chunking: "bg-amber-50 text-amber-700",
  embedding: "bg-blue-50 text-blue-700",
  ready: "bg-emerald-50 text-emerald-700",
  failed: "bg-red-50 text-red-700",
};

const ACTIVE_STATUSES: Doc["status"][] = ["queued", "parsing", "chunking", "embedding"];

const CLASSIFICATION_LABEL: Record<number, string> = {
  1: "全公司",
  2: "本部门",
  3: "仅自己",
};

export default function DocPane({ onChanged }: Props) {
  const [docs, setDocs] = useState<Doc[]>([]);
  const [tab, setTab] = useState<"docs" | "trash">("docs");
  const [trash, setTrash] = useState<Doc[]>([]);
  const [keyword, setKeyword] = useState("");
  const [classification, setClassification] = useState(1);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [notice, setNotice] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const loadTrash = useCallback(async () => {
    try {
      setTrash(await api.listTrash());
    } catch (err) {
      setNotice({ kind: "err", text: err instanceof Error ? err.message : "加载回收站失败" });
    }
  }, []);

  useEffect(() => {
    if (tab === "trash") loadTrash();
  }, [tab, loadTrash]);

  async function restoreDoc(id: string) {
    try {
      const r = await api.restoreDoc(id);
      setNotice({ kind: "ok", text: r.message });
      await loadTrash();
      onChanged();
    } catch (err) {
      setNotice({ kind: "err", text: err instanceof Error ? err.message : "恢复失败" });
    }
  }

  async function purgeDoc(id: string) {
    // 彻底删除不可恢复：必须二次确认（不做“点了就没了”的事）
    if (!window.confirm("彻底删除后无法恢复（内容、切片、原文全部销毁），确定继续？")) return;
    try {
      await api.purgeDoc(id);
      setNotice({ kind: "ok", text: "已彻底删除" });
      await loadTrash();
      onChanged();
    } catch (err) {
      setNotice({ kind: "err", text: err instanceof Error ? err.message : "删除失败" });
    }
  }

  const load = useCallback(async () => {
    try {
      const data = await api.listDocuments(keyword);
      setDocs(data);
    } catch (err) {
      setNotice({ kind: "err", text: err instanceof Error ? err.message : "加载文档失败" });
    } finally {
      setLoading(false);
    }
  }, [keyword]);

  useEffect(() => {
    load();
  }, [load]);

  const hasActive = useMemo(() => docs.some((d) => ACTIVE_STATUSES.includes(d.status)), [docs]);

  useEffect(() => {
    if (!hasActive) return;
    const timer = setInterval(async () => {
      try {
        const data = await api.listDocuments(keyword);
        setDocs(data);
        if (!data.some((d) => ACTIVE_STATUSES.includes(d.status))) onChanged();
      } catch {
        /* 轮询失败忽略 */
      }
    }, 2000);
    return () => clearInterval(timer);
  }, [hasActive, keyword, onChanged]);

  async function handleFiles(files: FileList | File[]) {
    const list = Array.from(files);
    if (!list.length) return;
    setUploading(true);
    setNotice(null);
    try {
      const res = await api.uploadFiles(list, { classification });
      const okCount = res.results.filter((r) => r.ok && !r.duplicate).length;
      const dupCount = res.results.filter((r) => r.duplicate).length;
      const fail = res.results.filter((r) => !r.ok);
      const parts = [`成功入队 ${okCount} 个`];
      if (dupCount) parts.push(`重复跳过 ${dupCount} 个`);
      if (fail.length) parts.push(`失败 ${fail.length} 个（${fail[0].message}）`);
      setNotice({ kind: fail.length ? "err" : "ok", text: parts.join("，") });
      await load();
      onChanged();
    } catch (err) {
      setNotice({ kind: "err", text: err instanceof Error ? err.message : "上传失败" });
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  }

  async function remove(doc: Doc) {
    if (!window.confirm(`确定删除《${doc.filename}》？其切片索引会一并清除。`)) return;
    try {
      await api.deleteDocument(doc.id);
      await load();
      onChanged();
    } catch (err) {
      setNotice({ kind: "err", text: err instanceof Error ? err.message : "删除失败" });
    }
  }

  async function reindex(doc: Doc) {
    try {
      await api.reindexDocument(doc.id);
      await load();
    } catch (err) {
      setNotice({ kind: "err", text: err instanceof Error ? err.message : "重建失败" });
    }
  }

  return (
    <div className="h-full overflow-y-auto px-4 py-6 sm:px-8">
      <div className="mx-auto max-w-5xl">
        <div className="mb-4 flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-ink-900">
              {tab === "docs" ? "知识库文档" : "回收站"}
            </h2>
            <p className="mt-0.5 text-sm text-ink-500">
              {tab === "docs"
                ? "支持 PDF / Word / Excel / PPT / Markdown / TXT，可一次性批量上传"
                : "已删除的文档仍保留切片与原文，恢复后立即可搜；清空后才能彻底销毁"}
            </p>
          </div>
          <div className="flex items-center gap-1 rounded-lg bg-ink-100 p-1 text-xs font-medium">
            <button
              onClick={() => setTab("docs")}
              className={`rounded-md px-3 py-1.5 transition ${tab === "docs" ? "bg-white text-ink-900 shadow-sm" : "text-ink-500"}`}
            >
              文档
            </button>
            <button
              onClick={() => setTab("trash")}
              className={`rounded-md px-3 py-1.5 transition ${tab === "trash" ? "bg-white text-ink-900 shadow-sm" : "text-ink-500"}`}
            >
              回收站
            </button>
          </div>
        </div>

        {tab === "trash" ? (
          <>
            {notice && (
              <div
                className={`mb-4 rounded-lg px-3 py-2 text-sm ${
                  notice.kind === "ok" ? "bg-emerald-50 text-emerald-700" : "bg-red-50 text-red-700"
                }`}
              >
                {notice.text}
              </div>
            )}
            <div className="card overflow-hidden">
              <table className="w-full text-sm">
                <thead className="bg-ink-50 text-left text-xs uppercase tracking-wide text-ink-500">
                  <tr>
                    <th className="px-4 py-2.5 font-medium">文件</th>
                    <th className="hidden px-3 py-2.5 font-medium sm:table-cell">大小</th>
                    <th className="px-4 py-2.5 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-ink-100">
                  {trash.length === 0 && (
                    <tr>
                      <td colSpan={3} className="px-4 py-10 text-center text-ink-400">
                        回收站为空
                      </td>
                    </tr>
                  )}
                  {trash.map((d) => (
                    <tr key={d.id}>
                      <td className="max-w-[320px] truncate px-4 py-2.5">
                        <span className="text-ink-900">{d.filename}</span>
                        <span className="ml-2 text-[11px] text-ink-400">{d.ext}</span>
                      </td>
                      <td className="hidden px-3 py-2.5 text-ink-500 sm:table-cell">
                        {formatBytes(d.size_bytes)}
                      </td>
                      <td className="px-4 py-2.5 text-right">
                        <button className="btn-ghost mr-1" onClick={() => restoreDoc(d.id)}>
                          恢复
                        </button>
                        <button
                          className="rounded-md px-2 py-1 text-xs text-red-600 hover:bg-red-50"
                          onClick={() => purgeDoc(d.id)}
                        >
                          彻底删除
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
        <>
        <div className="mb-4 flex flex-wrap items-end justify-between gap-3">
          <div />
          <div className="flex items-center gap-2">
            <select
              className="input w-28"
              value={classification}
              onChange={(e) => setClassification(Number(e.target.value))}
              title="可见范围"
            >
              <option value={1}>全公司</option>
              <option value={2}>本部门</option>
              <option value={3}>仅自己</option>
            </select>
            <input
              className="input w-52"
              placeholder="搜索文件名"
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
            />
            <button className="btn-primary" onClick={() => fileInputRef.current?.click()} disabled={uploading}>
              {uploading ? "上传中…" : "上传文档"}
            </button>
          </div>
        </div>

        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => e.target.files && handleFiles(e.target.files)}
        />

        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            if (e.dataTransfer.files?.length) handleFiles(e.dataTransfer.files);
          }}
          className={`mb-4 rounded-xl border-2 border-dashed px-4 py-6 text-center text-sm transition ${
            dragging ? "border-blue-400 bg-blue-50 text-blue-700" : "border-ink-200 bg-white text-ink-500"
          }`}
        >
          把文件拖到这里批量上传，或
          <button className="mx-1 font-medium text-blue-600 hover:underline" onClick={() => fileInputRef.current?.click()}>
            选择文件
          </button>
        </div>

        {notice && (
          <div
            className={`mb-4 rounded-lg px-3 py-2 text-sm ${
              notice.kind === "ok" ? "bg-emerald-50 text-emerald-700" : "bg-red-50 text-red-700"
            }`}
          >
            {notice.text}
          </div>
        )}

        <div className="card overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-ink-50 text-left text-xs uppercase tracking-wide text-ink-500">
              <tr>
                <th className="px-4 py-2.5 font-medium">文件</th>
                <th className="px-3 py-2.5 font-medium">状态</th>
                <th className="hidden px-3 py-2.5 font-medium sm:table-cell">大小</th>
                <th className="hidden px-3 py-2.5 font-medium sm:table-cell">切片</th>
                <th className="px-4 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-ink-100">
              {loading && (
                <tr>
                  <td colSpan={5} className="px-4 py-10 text-center text-ink-400">
                    加载中…
                  </td>
                </tr>
              )}
              {!loading && docs.length === 0 && (
                <tr>
                  <td colSpan={5} className="px-4 py-12 text-center text-ink-400">
                    还没有文档，先上传一批吧
                  </td>
                </tr>
              )}
              {docs.map((doc) => (
                <tr key={doc.id} className="align-middle hover:bg-ink-50/60">
                  <td className="max-w-[280px] px-4 py-2.5">
                    <div className="truncate font-medium text-ink-800" title={doc.filename}>
                      {doc.filename}
                    </div>
                    <div className="mt-0.5 text-xs text-ink-400">
                      {CLASSIFICATION_LABEL[doc.classification ?? 1] ?? "全公司"} · {" "}
                      {doc.department && doc.department !== "default" ? `${doc.department} · ` : ""}
                      {doc.parser ? `${doc.parser} · ` : ""}
                      {new Date(doc.created_at).toLocaleString("zh-CN", { hour12: false })}
                    </div>
                  </td>
                  <td className="px-3 py-2.5">
                    <span className={`chip ${STATUS_STYLE[doc.status]}`}>
                      {STATUS_LABEL[doc.status]}
                      {ACTIVE_STATUSES.includes(doc.status) ? ` ${doc.progress}%` : ""}
                    </span>
                    {ACTIVE_STATUSES.includes(doc.status) && (
                      <div className="mt-1 h-1 w-24 overflow-hidden rounded bg-ink-100">
                        <div className="h-full rounded bg-blue-500 transition-all" style={{ width: `${doc.progress}%` }} />
                      </div>
                    )}
                    {doc.status === "failed" && doc.error && (
                      <div className="mt-1 max-w-[220px] text-[11px] leading-4 text-red-500" title={doc.error}>
                        {doc.error.slice(0, 60)}
                      </div>
                    )}
                  </td>
                  <td className="hidden px-3 py-2.5 text-ink-600 sm:table-cell">{formatBytes(doc.size_bytes)}</td>
                  <td className="hidden px-3 py-2.5 text-ink-600 sm:table-cell">{doc.chunk_count || "-"}</td>
                  <td className="px-4 py-2.5 text-right">
                    {doc.can_manage && (
                      <>
                        <button className="mr-1 text-xs text-ink-500 hover:text-ink-900" onClick={() => reindex(doc)}>
                          重建
                        </button>
                        <button className="text-xs text-red-500 hover:text-red-700" onClick={() => remove(doc)}>
                          删除
                        </button>
                      </>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <p className="mt-3 text-xs text-ink-400">
          提示：相同内容的文件会自动去重；上传后由后台任务解析与向量化，可离开此页面。
          删除后进入回收站（可恢复），彻底删除才释放存储与切片。
        </p>
        </>
        )}
      </div>
    </div>
  );
}
