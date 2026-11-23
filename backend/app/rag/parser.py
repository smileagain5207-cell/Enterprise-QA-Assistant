"""文档解析：markitdown 统一入口，PyMuPDF 兜底抽取 PDF 文本。"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

PLAIN_TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}

# markitdown 会把文档里的图片转成 ``![](data:image/png;base64...)`` 这种占位符，
# 对检索没有任何价值，还会污染 BM25 词表，统一剔掉。
_IMG_INLINE_RE = re.compile(r"!\[[^\]]*\]\(\s*data:[^)]*\)", re.IGNORECASE)
_IMG_FILE_RE = re.compile(
    r"!\[[^\]]*\]\([^)]*\.(?:png|jpe?g|gif|bmp|webp|emf|wmf|svg)(?:\?[^)]*)?\)", re.IGNORECASE
)
_BASE64_BLOB_RE = re.compile(r"data:image/[a-zA-Z+]+;base64,[A-Za-z0-9+/=\s]{100,}")


def _strip_images(text: str) -> str:
    text = _IMG_INLINE_RE.sub("", text)
    text = _IMG_FILE_RE.sub("", text)
    text = _BASE64_BLOB_RE.sub("", text)
    return text


class ParseError(RuntimeError):
    pass


def _read_plain(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="ignore")


def _markitdown(path: Path) -> str:
    from markitdown import MarkItDown

    converter = MarkItDown(enable_plugins=False)
    result = converter.convert(str(path))
    return (result.text_content or "") if result else ""


def _pdf_text(path: Path) -> tuple[str, int]:
    import fitz  # PyMuPDF

    parts: list[str] = []
    with fitz.open(str(path)) as doc:
        page_count = doc.page_count
        for page in doc:
            parts.append(page.get_text("text") or "")
    return "\n\n".join(parts), page_count


def _pdf_pages(path: Path) -> tuple[list[str], int]:
    """逐页抽取文本，返回 (每页文本列表, 页数)。用于把切片映射到真实页码。"""
    import fitz  # PyMuPDF

    pages: list[str] = []
    with fitz.open(str(path)) as doc:
        for page in doc:
            pages.append(page.get_text("text") or "")
        return pages, doc.page_count


def _pdf_page_count(path: Path) -> int:
    try:
        import fitz

        with fitz.open(str(path)) as doc:
            return doc.page_count
    except Exception:  # noqa: BLE001
        return 0


def _parse_sync(path_str: str) -> dict:
    path = Path(path_str)
    ext = path.suffix.lower()
    text = ""
    parser = "markitdown"
    page_count = 0
    pages: list[str] = []

    if ext in PLAIN_TEXT_EXT:
        text = _read_plain(path)
        parser = "plain"
    else:
        try:
            text = _markitdown(path)
        except Exception as exc:  # noqa: BLE001
            log.warning("markitdown 解析失败 %s: %s", path.name, exc)
            text = ""

        if ext == ".pdf":
            # 不管 markitdown 是否成功，都逐页抽一次：
            # 切片要靠它映射到「真实页码」，而不是按字符比例猜页。
            try:
                pages, page_count = _pdf_pages(path)
            except Exception as exc:  # noqa: BLE001
                log.warning("PyMuPDF 逐页抽取失败 %s: %s", path.name, exc)
                pages, page_count = [], _pdf_page_count(path)

            if len(text.strip()) < 40:
                # markitdown 抽不出内容（扫描件 / 复杂版面）时用 PyMuPDF 结果
                text = "\n\n".join(pages)
                parser = "pymupdf"
                if not text.strip():
                    raise ParseError("未能从该 PDF 提取到文字（可能是扫描件，需要 OCR，本期暂不支持）")

    text = text.replace("\x00", "").strip()
    text = _strip_images(text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 20:
        if ext == ".pdf":
            raise ParseError("未能从该 PDF 提取到文字（可能是扫描件，需要 OCR，本期暂不支持）")
        raise ParseError("未能从该文件提取到有效文字内容")

    return {"text": text, "page_count": page_count, "parser": parser, "pages": pages}


async def parse_file(path_str: str) -> dict:
    """在线程池里执行同步解析，避免阻塞事件循环。"""
    return await asyncio.to_thread(_parse_sync, path_str)
