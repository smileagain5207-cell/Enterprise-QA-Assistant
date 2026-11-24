"use client";

import { useCallback, useEffect, useState } from "react";
import { api, type AuditLog, type FeedbackStats, type User } from "@/lib/api";

type Props = {
  user: User;
};

const ACTION_LABEL: Record<string, string> = {
  login: "登录",
  login_failed: "登录失败",
  logout: "登出",
  register: "注册",
  password_change: "改密",
  user_create: "创建用户",
  upload: "上传",
  delete: "删除（进回收站）",
  restore: "恢复",
  purge: "彻底删除",
  chat: "问答",
  feedback: "反馈",
};

/** 设置页：改密（所有人）+ 审计日志 / 反馈统计（仅管理员） */
export default function SettingsPane({ user }: Props) {
  const isAdmin = user.role === "admin";

  // ---- 改密 ----
  const [oldPwd, setOldPwd] = useState("");
  const [newPwd, setNewPwd] = useState("");
  const [confirmPwd, setConfirmPwd] = useState("");
  const [pwdBusy, setPwdBusy] = useState(false);
  const [pwdNotice, setPwdNotice] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  async function changePassword() {
    setPwdNotice(null);
    if (newPwd !== confirmPwd) {
      setPwdNotice({ kind: "err", text: "两次输入的新密码不一致" });
      return;
    }
    setPwdBusy(true);
    try {
      await api.changePassword(oldPwd, newPwd);
      setOldPwd("");
      setNewPwd("");
      setConfirmPwd("");
      setPwdNotice({ kind: "ok", text: "密码已修改，其他设备上的登录已全部失效" });
    } catch (err) {
      setPwdNotice({ kind: "err", text: err instanceof Error ? err.message : "修改失败" });
    } finally {
      setPwdBusy(false);
    }
  }

  // ---- 审计日志 ----
  const [logs, setLogs] = useState<AuditLog[]>([]);
  const [action, setAction] = useState("");
  const [loadingLogs, setLoadingLogs] = useState(false);

  const loadLogs = useCallback(async () => {
    if (!isAdmin) return;
    setLoadingLogs(true);
    try {
      const data = await api.auditLogs(100, action);
      setLogs(data.items);
    } catch {
      setLogs([]);
    } finally {
      setLoadingLogs(false);
    }
  }, [isAdmin, action]);

  // ---- 反馈统计 ----
  const [fb, setFb] = useState<FeedbackStats | null>(null);

  useEffect(() => {
    loadLogs();
  }, [loadLogs]);

  useEffect(() => {
    if (!isAdmin) return;
    api
      .feedbackStats(30)
      .then(setFb)
      .catch(() => setFb(null));
  }, [isAdmin]);

  return (
    <div className="h-full overflow-y-auto px-4 py-6 sm:px-8">
      <div className="mx-auto max-w-5xl space-y-6">
        {/* 账号信息 + 改密 */}
        <section className="card p-5">
          <h2 className="text-lg font-semibold text-ink-900">账号设置</h2>
          <p className="mt-0.5 text-sm text-ink-500">
            {user.email}
            {user.department ? ` · 部门 ${user.department}` : ""} · {isAdmin ? "管理员" : "普通用户"}
          </p>

          <div className="mt-4 grid max-w-md gap-3">
            <label className="grid gap-1 text-xs text-ink-500">
              当前密码
              <input
                className="input"
                type="password"
                autoComplete="current-password"
                value={oldPwd}
                onChange={(e) => setOldPwd(e.target.value)}
              />
            </label>
            <label className="grid gap-1 text-xs text-ink-500">
              新密码（至少 8 位，需同时包含字母和数字）
              <input
                className="input"
                type="password"
                autoComplete="new-password"
                value={newPwd}
                onChange={(e) => setNewPwd(e.target.value)}
              />
            </label>
            <label className="grid gap-1 text-xs text-ink-500">
              确认新密码
              <input
                className="input"
                type="password"
                autoComplete="new-password"
                value={confirmPwd}
                onChange={(e) => setConfirmPwd(e.target.value)}
              />
            </label>

            {pwdNotice && (
              <div
                className={`rounded-lg px-3 py-2 text-sm ${
                  pwdNotice.kind === "ok" ? "bg-emerald-50 text-emerald-700" : "bg-red-50 text-red-700"
                }`}
              >
                {pwdNotice.text}
              </div>
            )}

            <button
              className="btn-primary w-fit"
              onClick={changePassword}
              disabled={pwdBusy || !oldPwd || !newPwd}
            >
              {pwdBusy ? "提交中…" : "修改密码"}
            </button>
            <p className="text-[11px] text-ink-400">
              改密后该账号在所有设备上的登录凭证立即失效（token_version 递增）。
            </p>
          </div>
        </section>

        {isAdmin && (
          <>
            {/* 反馈统计 */}
            <section className="card p-5">
              <h2 className="text-lg font-semibold text-ink-900">回答反馈（近 30 天）</h2>
              {!fb ? (
                <p className="mt-3 text-sm text-ink-400">加载中…</p>
              ) : (
                <>
                  <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
                    <div className="rounded-lg bg-ink-50 px-3 py-2">
                      <p className="text-[11px] text-ink-500">总数</p>
                      <p className="text-lg font-semibold text-ink-900">{fb.summary.total}</p>
                    </div>
                    <div className="rounded-lg bg-emerald-50 px-3 py-2">
                      <p className="text-[11px] text-emerald-700">有用</p>
                      <p className="text-lg font-semibold text-emerald-700">{fb.summary.up}</p>
                    </div>
                    <div className="rounded-lg bg-red-50 px-3 py-2">
                      <p className="text-[11px] text-red-700">没用</p>
                      <p className="text-lg font-semibold text-red-700">{fb.summary.down}</p>
                    </div>
                    <div className="rounded-lg bg-ink-50 px-3 py-2">
                      <p className="text-[11px] text-ink-500">满意度</p>
                      <p className="text-lg font-semibold text-ink-900">
                        {fb.summary.satisfaction == null
                          ? "—"
                          : `${Math.round(fb.summary.satisfaction * 100)}%`}
                      </p>
                    </div>
                  </div>

                  {fb.recent_down.length > 0 && (
                    <div className="mt-4">
                      <p className="mb-1 text-xs font-medium text-ink-500">最近被点踩的回答</p>
                      <ul className="divide-y divide-ink-100 text-sm">
                        {fb.recent_down.slice(0, 5).map((r) => (
                          <li key={r.id} className="flex gap-3 py-2">
                            <span className="shrink-0 text-[11px] text-ink-400">
                              {r.created_at.slice(5, 16).replace("T", " ")}
                            </span>
                            <span className="text-ink-700">{r.comment || "（未填原因）"}</span>
                            <span className="ml-auto shrink-0 text-[11px] text-ink-400">{r.email}</span>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </>
              )}
            </section>

            {/* 审计日志 */}
            <section className="card overflow-hidden">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-ink-100 px-5 py-3">
                <div>
                  <h2 className="text-lg font-semibold text-ink-900">审计日志</h2>
                  <p className="text-[11px] text-ink-400">最近 100 条，含登录、上传、删除、问答等操作</p>
                </div>
                <div className="flex items-center gap-2">
                  <select className="input w-36" value={action} onChange={(e) => setAction(e.target.value)}>
                    <option value="">全部操作</option>
                    {Object.entries(ACTION_LABEL).map(([k, v]) => (
                      <option key={k} value={k}>
                        {v}
                      </option>
                    ))}
                  </select>
                  <button className="btn-ghost" onClick={loadLogs} disabled={loadingLogs}>
                    {loadingLogs ? "刷新中…" : "刷新"}
                  </button>
                </div>
              </div>

              <div className="max-h-[420px] overflow-y-auto">
                <table className="w-full text-sm">
                  <thead className="sticky top-0 bg-ink-50 text-left text-xs uppercase tracking-wide text-ink-500">
                    <tr>
                      <th className="px-4 py-2 font-medium">时间</th>
                      <th className="px-3 py-2 font-medium">操作人</th>
                      <th className="px-3 py-2 font-medium">动作</th>
                      <th className="hidden px-3 py-2 font-medium sm:table-cell">对象</th>
                      <th className="hidden px-3 py-2 font-medium md:table-cell">详情</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-ink-100">
                    {logs.length === 0 && (
                      <tr>
                        <td colSpan={5} className="px-4 py-8 text-center text-ink-400">
                          {loadingLogs ? "加载中…" : "暂无记录"}
                        </td>
                      </tr>
                    )}
                    {logs.map((log) => (
                      <tr key={log.id} className={log.ok ? "" : "bg-red-50/40"}>
                        <td className="whitespace-nowrap px-4 py-2 text-[11px] text-ink-400">
                          {log.created_at.slice(5, 16).replace("T", " ")}
                        </td>
                        <td className="max-w-[140px] truncate px-3 py-2 text-ink-700">
                          {log.actor_email || "—"}
                        </td>
                        <td className="whitespace-nowrap px-3 py-2">
                          <span className={`chip ${log.ok ? "bg-ink-100 text-ink-700" : "bg-red-100 text-red-700"}`}>
                            {ACTION_LABEL[log.action] || log.action}
                          </span>
                        </td>
                        <td className="hidden max-w-[160px] truncate px-3 py-2 text-[11px] text-ink-500 sm:table-cell">
                          {log.target_type}
                          {log.target_id ? ` · ${String(log.target_id).slice(0, 8)}` : ""}
                        </td>
                        <td className="hidden max-w-[240px] truncate px-3 py-2 text-[11px] text-ink-400 md:table-cell">
                          {Object.keys(log.detail || {}).length
                            ? Object.entries(log.detail)
                                .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`)
                                .join(" ")
                            : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          </>
        )}
      </div>
    </div>
  );
}
