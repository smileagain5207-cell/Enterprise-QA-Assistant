"""结构感知切分：按 markdown 标题分节，再按段落/句子打包成固定长度切片。"""

from __future__ import annotations

import bisect
import re

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
SENTENCE_RE = re.compile(r"(?<=[。！？；!?;\.])\s*")
_WS_RE = re.compile(r"\s+")


def _squash(text: str) -> tuple[str, list[int]]:
    """去掉所有空白并返回「压缩后字符 → 原字符下标」映射。

    为什么要压缩：markitdown 输出的换行/空格与 PyMuPDF 逐页抽取的不一致，
    直接 find 会大量失败；把两边的空白都抹掉再匹配，鲁棒性高很多。
    """
    out: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(text):
        if not ch.isspace():
            out.append(ch)
            idx.append(i)
    return "".join(out), idx


class PageLocator:
    """把切片文本定位到真实页码。

    做法：把每页文本压缩（去空白）后拼接，记录每页在拼接串中的起始偏移；
    再把切片压缩后在上串里 find，命中位置 → 页号。
    找不到就返回 None（宁可“没有页码”，也不给错页码）。
    """

    def __init__(self, pages: list[str] | None) -> None:
        self.pages = pages or []
        self._blob = ""
        self._page_starts: list[int] = []
        if self.pages:
            parts = []
            cursor = 0
            for p in self.pages:
                sq, _ = _squash(p or "")
                self._page_starts.append(cursor)
                parts.append(sq)
                cursor += len(sq)
            self._blob = "".join(parts)

    @property
    def enabled(self) -> bool:
        return bool(self._blob)

    def _page_of_offset(self, offset: int) -> int:
        # bisect 找到最后一个 start <= offset 的页
        return bisect.bisect_right(self._page_starts, offset)  # 1-based 页号

    def locate(self, text: str) -> tuple[int | None, int | None]:
        if not self.enabled or not text:
            return None, None
        sq, _ = _squash(text)
        if not sq:
            return None, None
        # 用前 40 字定位开头，用后 40 字定位结尾，减少重叠/改写导致的误判
        head = sq[:40]
        start = self._blob.find(head)
        if start < 0:
            return None, None
        tail = sq[-40:]
        end = self._blob.find(tail, start)
        end = start + len(sq) - 1 if end < 0 else end + len(tail) - 1
        return self._page_of_offset(start), self._page_of_offset(end)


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

    # 二次清洗：去掉纯重叠产生的小尾巴。
    # 但**不能把所有切片都洗掉**：制度条文这类文档每个小节只有一行（如「1 级，全公司可见」），
    # 全部短于 20 字，过滤干净后正文就变成 0 片，整篇文档会被判为「未识别到可用内容」而入库失败。
    kept = [c.strip() for c in chunks if len(c.strip()) >= 20]
    return kept or [c.strip() for c in chunks]


def chunk_text(
    text: str,
    chunk_size: int = 700,
    chunk_overlap: int = 120,
    page_count: int = 0,
    pages: list[str] | None = None,
) -> list[dict]:
    """返回 [{'seq','heading','content','page_from','page_to'}]。

    页码策略：
      * 传入 pages（PDF 逐页文本）→ 按真实页面定位，找不到留 None；
      * 未传 pages 但给了 page_count（非 PDF 等）→ 不再按字符比例猜测，直接 None。
    旧实现按字符比例估算页码，会被客户点开引用当场验伪，故废弃。
    """
    text = _clean(text)
    if not text:
        return []

    locator = PageLocator(pages)
    out: list[dict] = []
    seq = 0

    for heading, body in _sections(text):
        for piece in _pack(body, chunk_size, chunk_overlap):
            if locator.enabled:
                page_from, page_to = locator.locate(piece)
            else:
                page_from = page_to = None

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
