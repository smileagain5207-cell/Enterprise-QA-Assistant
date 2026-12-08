"""引用可核验率：答案里的关键数字能不能在引用片段或工具输出里找到。

口径（写死在这里，避免自欺）：
  1. 从答案里抽长度 ≥3 的数字（去掉千分位、百分比符号）；
  2. 证据 = 命中引用片段的 snippet + 本轮工具输出（SQL/compute 的 stdout/value）；
  3. 单个数字在证据里能找到 → 可核验；找不到 → 不可核验；
  4. 可核验率 = 可核验数字数 / 全部关键数字数。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import asyncpg
import httpx

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
env: dict[str, str] = {}
for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()

QUESTIONS = [
    "上海到洛杉矶 40HQ 多少钱？有效期到什么时候？",
    "这些运价表里 40HQ 一共多少条？加起来多少钱？",
    "宁波到洛杉矶的 20GP 报价是多少？",
    "128400 和 96000 按 6% 算税额合计，用工具算",
    "上海到长滩的 40GP 和 40HQ 分别多少钱？",
    "这些运价表里 20GP 最低和最高价分别是多少？",
]

NUM_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{3,}(?:\.\d+)?")
CITE_RE = re.compile(r"\[(\d{1,2})\]")


def numbers(text: str) -> list[str]:
    """抽关键数字，并做归一：`10,920` / `10920.0` / `10920` 视为同一个数。

    不归一就会假阳性：答案写 10,920，工具输出写 10920.0，字面不等但实际一致。
    """
    out: list[str] = []
    for m in NUM_RE.findall(text or ""):
        raw = m.replace(",", "")
        try:
            value = float(raw)
        except ValueError:
            continue
        canon = str(int(value)) if value.is_integer() else f"{value:.2f}".rstrip("0").rstrip(".")
        if canon not in out:
            out.append(canon)
    return out


def main() -> int:
    c = httpx.Client(base_url="http://localhost:8000", timeout=300)
    r = c.post("/api/auth/login", json={"email": env["ADMIN_EMAIL"], "password": env["ADMIN_PASSWORD"]})
    c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"

    dsn = (f"postgresql://{env.get('POSTGRES_USER', 'rag')}:{env.get('POSTGRES_PASSWORD', 'rag')}"
           f"@localhost:5432/{env.get('POSTGRES_DB', 'rag')}")

    total_nums = verified_nums = 0
    rows = []

    for q in QUESTIONS:
        answer, cites, tool_evidence = [], [], []
        with c.stream("POST", "/api/chat", json={"question": q, "top_k": 6}) as resp:
            event = ""
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    try:
                        data = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if event == "token":
                        answer.append(data.get("t", ""))
                    elif event == "citations":
                        cites.extend(data.get("items") or [])
                    elif event == "tool_result":
                        tool_evidence.append(str(data.get("value")))
                        tool_evidence.append(str(data.get("stdout") or ""))

        text = "".join(answer)
        # 证据 = 引用片段全文（从库里取，snippet 只有 300 字会截断） + 工具输出
        chunk_ids = [c0.get("chunk_id") for c0 in cites if c0.get("chunk_id")]
        contents = asyncio.run(_fetch_chunks(dsn, chunk_ids))
        evidence = " ".join(contents + tool_evidence)
        evidence_nums = set(numbers(evidence))

        key_nums = numbers(text)
        ok_nums = [n for n in key_nums if n in evidence_nums]
        bad_refs = [int(i) for i in CITE_RE.findall(text) if int(i) > len(cites)]

        total_nums += len(key_nums)
        verified_nums += len(ok_nums)
        rows.append({
            "question": q,
            "answer_chars": len(text),
            "citations": len(cites),
            "numbers": len(key_nums),
            "verified": len(ok_nums),
            "missing": [n for n in key_nums if n not in evidence_nums][:5],
            "invalid_refs": bad_refs,
        })
        print(f"· {q[:30]:<32} 字数 {len(text):<4} 引用 {len(cites):<2} 数字 {len(key_nums):<2} "
              f"可核验 {len(ok_nums):<2} 漏 {[n for n in key_nums if n not in evidence_nums][:3]}")

    rate = verified_nums / total_nums * 100 if total_nums else 0.0
    cite_ok = sum(1 for r in rows if r["citations"] > 0) / len(rows) * 100
    print(f"\n引用可核验率（数字维度，对比引用全文）：{verified_nums}/{total_nums} = {rate:.1f}%")
    print(f"有引用的回答占比：{cite_ok:.0f}%    无效引用总数：{sum(len(r['invalid_refs']) for r in rows)}")
    (ROOT / "_samples" / "citation_report.json").write_text(
        json.dumps({"rate": rate, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0


async def _fetch_chunks(dsn: str, chunk_ids: list) -> list[str]:
    if not chunk_ids:
        return []
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT content FROM chunks WHERE id = ANY($1::bigint[])",
            [int(x) for x in chunk_ids],
        )
        return [r["content"] for r in rows]
    finally:
        await conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
