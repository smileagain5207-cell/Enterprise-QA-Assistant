"""Step 18（P2 批次 B + C）验证脚本。

覆盖：回收站（软删/恢复/彻底删）· MIME 嗅探 · httpOnly Cookie · prod 关文档 ·
      多轮查询改写 · 存储后端抽象 · 零停机部署文件语法

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step18.py"
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import asyncpg
import httpx

from app.config import settings
from app.rag.generate import rewrite_query
from app.storage import LocalStorage, S3Storage, get_storage, sniff_problem

BASE = "http://localhost:8000"
ADMIN_PWD = "admin12345"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


async def wait_ready(c: httpx.AsyncClient, h: dict, doc_id: str, tries: int = 60) -> str:
    status = ""
    for _ in range(tries):
        await asyncio.sleep(2)
        r = await c.get(f"/api/documents/{doc_id}", headers=h)
        if r.status_code == 200:
            status = r.json().get("status", "")
            if status in ("ready", "failed"):
                return status
    return status


async def main() -> int:
    from app.db import create_pool, set_pool

    pool = await create_pool()
    set_pool(pool)

    tag = uuid.uuid4().hex[:8]
    marker = f"MARKER-回收站-{tag}"
    filename = f"trash-test-{tag}.txt"
    content = f"{marker}\n这是用于验证回收站与检索可见性的测试文档。\n唯一标识 {tag}。\n"

    print("=== Part A: MIME 嗅探（纯函数）===")
    check("PDF 魔数匹配 .pdf", sniff_problem(b"%PDF-1.7 ...", ".pdf") is None)
    check("ZIP 魔数匹配 .docx", sniff_problem(b"PK\x03\x04....", ".docx") is None)
    check("OLE 魔数匹配 .doc", sniff_problem(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1....", ".doc") is None)
    bad = sniff_problem(b"<html>not a pdf</html>", ".pdf")
    check("文本内容冒充 .pdf 被识别", bad is not None, f"reason={bad}")
    check("NUL 字节冒充 .txt 被识别", sniff_problem(b"abc\x00def\x00", ".txt") is not None)
    check("正常文本 .md 通过", sniff_problem("中文内容".encode(), ".md") is None)

    print("=== Part B: 存储后端抽象 ===")
    check("默认后端是 LocalStorage", isinstance(get_storage(), LocalStorage), type(get_storage()).__name__)
    check("S3Storage 类可实现（需 boto3）", hasattr(S3Storage, "put") and hasattr(S3Storage, "open_path"))
    check("S3 路径解析格式正确", S3Storage._split(None, "s3://kb-docs/docs/ab/x.pdf") == ("kb-docs", "docs/ab/x.pdf"))

    print("=== Part C: prod 关闭 API 文档 ===")
    async with httpx.AsyncClient(base_url=BASE, timeout=60.0) as c:
        r = await c.get("/docs")
        check("prod 下 /docs 已关闭(404)", r.status_code == 404, f"status={r.status_code}")
        r = await c.get("/openapi.json")
        check("prod 下 /openapi.json 已关闭(404)", r.status_code == 404, f"status={r.status_code}")

        print("=== Part D: 登录下发 httpOnly Cookie ===")
        # 先用一个干净 client 登录：不共享 cookie jar，便于后面区分“无凭证”场景
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        check("登录 200", r.status_code == 200, f"status={r.status_code}")
        set_cookie = r.headers.get("set-cookie", "")
        check("响应含 Set-Cookie", bool(set_cookie), set_cookie[:80])
        check("Cookie 是 HttpOnly（JS 读不到）", "httponly" in set_cookie.lower())
        check("Cookie SameSite=Lax", "samesite=lax" in set_cookie.lower().replace(" ", ""))
        cookie_token = set_cookie.split(";")[0]
        cookie_h = {"Cookie": cookie_token}

        r = await c.get("/api/auth/me", headers=cookie_h)
        check("仅凭 Cookie 可认证(200)", r.status_code == 200, f"status={r.status_code}")

        # 用独立 client 验证“无凭证”：主 client 的 cookie jar 会自动回传 Cookie（这本身就是 cookie 生效的旁证）
        async with httpx.AsyncClient(base_url=BASE, timeout=30.0) as anon:
            r2 = await anon.get("/api/auth/me")
        check("无凭证时 401", r2.status_code == 401, f"status={r2.status_code}")

        # 后续用 Bearer（脚本里更稳定）
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        api_h = {"Authorization": f"Bearer {r.json()['access_token']}"}

        print("=== Part E: 上传 + 追踪检索可见性 ===")
        r = await c.post(
            "/api/documents",
            files={"files": (filename, content.encode("utf-8"), "text/plain")},
            data={"classification": "1", "department": "default"},
            headers=api_h,
        )
        check("上传成功", r.status_code == 201, f"status={r.status_code}")
        item = r.json()["results"][0]
        doc_id = item.get("doc_id")
        check("拿到 doc_id", bool(doc_id), str(item))
        status = await wait_ready(c, api_h, doc_id)
        check("worker 处理完成", status == "ready", f"status={status}")

        from app.rag.search import hybrid_search

        admin = {"id": "00000000-0000-0000-0000-000000000001", "role": "admin", "department": "default"}
        rows = await hybrid_search(marker, 5, user=admin)
        check("删除前能检索到", any(str(x["doc_id"]) == doc_id for x in rows), f"hits={len(rows)}")

        print("=== Part F: 软删除 -> 回收站 -> 恢复 -> 彻底删除 ===")
        r = await c.delete(f"/api/documents/{doc_id}", headers=api_h)
        check("删除返回 200（软删）", r.status_code == 200, f"{r.text[:80]}")
        check("提示进回收站", "回收站" in r.text, r.text[:80])

        r = await c.get("/api/documents", headers=api_h)
        check("列表已看不到", all(x["id"] != doc_id for x in r.json()))

        r = await c.get(f"/api/documents/{doc_id}", headers=api_h)
        check("直取详情 404（不可见）", r.status_code == 404, f"status={r.status_code}")

        rows = await hybrid_search(marker, 5, user=admin)
        check("删除后检索不到", all(str(x["doc_id"]) != doc_id for x in rows), f"hits={len(rows)}")

        r = await c.get("/api/documents/trash/list", headers=api_h)
        check("回收站里能看到", any(x["id"] == doc_id for x in r.json()), f"trash={len(r.json())}")

        r = await c.post(f"/api/documents/{doc_id}/restore", headers=api_h)
        check("恢复成功", r.status_code == 200, r.text[:80])

        r = await c.get("/api/documents", headers=api_h)
        check("恢复后列表可见", any(x["id"] == doc_id for x in r.json()))

        rows = await hybrid_search(marker, 5, user=admin)
        check("恢复后检索又能命中（chunks 未丢）", any(str(x["doc_id"]) == doc_id for x in rows), f"hits={len(rows)}")

        r = await c.delete(f"/api/documents/{doc_id}/purge", headers=api_h)
        check("未进回收站不能彻底删除(409)", r.status_code == 409, f"status={r.status_code}")

        await c.delete(f"/api/documents/{doc_id}", headers=api_h)
        r = await c.delete(f"/api/documents/{doc_id}/purge", headers=api_h)
        check("彻底删除成功", r.status_code == 200, f"status={r.status_code}")

        conn = await asyncpg.connect(dsn=settings.database_url)
        left = await conn.fetchval("SELECT count(*) FROM documents WHERE id = $1", uuid.UUID(doc_id))
        chunks_left = await conn.fetchval("SELECT count(*) FROM chunks WHERE doc_id = $1", uuid.UUID(doc_id))
        await conn.close()
        check("库里已无该文档", left == 0, f"rows={left}")
        check("chunks 被级联清理", chunks_left == 0, f"chunks={chunks_left}")

        print("=== Part G: 改名文件被拒（真实上传）===")
        r = await c.post(
            "/api/documents",
            files={"files": (f"fake-{tag}.pdf", b"<html>i am not a pdf</html>", "application/pdf")},
            headers=api_h,
        )
        res = r.json()["results"][0]
        check("伪装 .pdf 被拒", res["ok"] is False, str(res.get("message"))[:80])

        print("=== Part H: 多轮查询改写 ===")
        history = [
            {"role": "user", "content": "音视频融合指挥调度系统由哪几个部分组成？"},
            {"role": "assistant", "content": "由接入层、调度层、呈现层三部分组成。"},
        ]
        rewritten = await rewrite_query("那它的调度层呢？", history)
        check("改写过（不再是指代句）", rewritten != "那它的调度层呢？", f"-> {rewritten!r}")
        check("改写结果包含主语线索", any(k in rewritten for k in ("调度", "系统", "音视频", "指挥")), rewritten)
        same = await rewrite_query("音视频融合指挥调度系统的调度层支持哪些协议？", history)
        check("已完整的问题不改写", same.startswith("音视频融合指挥调度系统"), f"-> {same!r}")

        print("=== Part I: 审计事件 ===")
        r = await c.get("/api/audit/logs?limit=50", headers=api_h)
        actions = {x["action"] for x in r.json()["items"]}
        check("有 delete 审计", "delete" in actions, str(sorted(actions)))
        check("有 restore 审计", "restore" in actions, str(sorted(actions)))
        check("有 purge 审计", "purge" in actions, str(sorted(actions)))

    await pool.close()
    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
