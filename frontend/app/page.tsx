"use client";

import { useEffect, useState } from "react";
import Login from "@/components/Login";
import Workspace from "@/components/Workspace";
import { api, getToken, setToken, type User } from "@/lib/api";

export default function Home() {
  const [user, setUser] = useState<User | null>(null);
  const [checking, setChecking] = useState(true);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      if (!getToken()) {
        setChecking(false);
        return;
      }
      try {
        const me = await api.me();
        if (!cancelled) setUser(me);
      } catch {
        setToken(null);
      } finally {
        if (!cancelled) setChecking(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  if (checking) {
    return (
      <div className="flex h-screen items-center justify-center text-sm text-ink-400">加载中…</div>
    );
  }

  if (!user) return <Login onAuthed={setUser} />;

  return (
    <Workspace
      user={user}
      onLogout={() => {
        setToken(null);
        setUser(null);
      }}
    />
  );
}
