"""结构感知切分：按 markdown 标题分节，再按段落/句子打包成固定长度切片。"""

from __future__ import annotations

import re

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
SENTENCE_RE = re.compile(r"(?<=[。！？；!?;\.])\s*")


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _sections(text: str) -> list[tuple[str, str]]:
    """按 markdown 标题切分，返回 [(标题路径, 正文)]。"""
    sections: list[tuple[str, str]] = []
    stack: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if body:
            sections.append((" > ".join(stack), body))
        buf.clear()

    for line in text.split("\n"):
        m = HEADING_RE.match(line)
        if m:
            flush()
            level = len(m.group(1))
            title = m.group(2).strip()
            stack = stack[: max(level - 1, 0)] + [title]
        else:
            buf.append(line)
    flush()
    return sections


def _split_sentences(paragraph: str, size: int, overlap: int) -> list[str]:
    """超长段落按句子切分。"""
    sentences = [s for s in SENTENCE_RE.split(paragraph) if s]
    out: list[str] = []
    cur = ""
    for sent in sentences:
        while len(sent) > size:  # 极端情况：单句就超长
            if cur:
                out.append(cur)
                cur = ""
            out.append(sent[:size])
            sent = sent[size - overlap :]
        if cur and len(cur) + len(sent) > size:
            out.append(cur)
            cur = cur[-overlap:] if overlap else ""
        cur += sent
    if cur.strip():
        out.append(cur)
    return out


def _tail(text: str, overlap: int) -> str:
    if overlap <= 0 or len(text) <= overlap:
        return ""
    tail = text[-overlap:]
    # 尽量从句子边界开始，避免切片开头半句话
    for sep in ("\n", "。", "！", "？", "；", ".", "!", "?"):
        idx = tail.find(sep)
        if 0 <= idx < len(tail) - 5:
            return tail[idx + 1 :].strip()
    return tail.strip()


def _pack(body: str, size: int, overlap: int) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    chunks: list[str] = []
    cur = ""
    for para in paragraphs:
        if len(para) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.extend(_split_sentences(para, size, overlap))
            continue
        if cur and len(cur) + len(para) + 1 > size:
            chunks.append(cur)
            cur = _tail(cur, overlap)
        cur = f"{cur}\n{para}".strip() if cur else para
    if cur.strip():
        chunks.append(cur)

    # 二次清洗：去掉纯重叠产生的小尾巴
    return [c.strip() for c in chunks if len(c.strip()) >= 20]


def chunk_text(
    text: str,
    chunk_size: int = 700,
    chunk_overlap: int = 120,
    page_count: int = 0,
) -> list[dict]:
    """返回 [{'seq','heading','content','page_from','page_to'}]，页码为按字符比例估算。"""
    text = _clean(text)
    if not text:
        return []

    total_chars = max(len(text), 1)
    cursor = 0
    out: list[dict] = []
    seq = 0

    for heading, body in _sections(text):
        for piece in _pack(body, chunk_size, chunk_overlap):
            start = cursor
            end = start + len(piece)
            cursor = end

            page_from = page_to = None
            if page_count > 0:
                page_from = min(page_count, int(start / total_chars * page_count) + 1)
                page_to = min(page_count, int(max(end - 1, start) / total_chars * page_count) + 1)

            out.append(
                {
                    "seq": seq,
                    "heading": heading,
                    "content": piece,
                    "page_from": page_from,
                    "page_to": page_to,
                }
            )
            seq += 1

    return out
