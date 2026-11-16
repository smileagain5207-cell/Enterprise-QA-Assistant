"""上传文件落盘（流式 + sha256 校验）。"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from fastapi import UploadFile

from .config import settings

# 允许的扩展名
ALLOWED_EXTENSIONS: set[str] = {
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".pptx",
    ".ppt",
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".html",
    ".htm",
    ".json",
}

_BLOCK = 1024 * 1024


class UploadError(ValueError):
    pass


async def save_upload(file: UploadFile, doc_id: uuid.UUID) -> dict:
    """把上传流写进数据目录，返回落盘信息。"""
    original = file.filename or "unnamed"
    ext = Path(original).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise UploadError(f"不支持的文件类型：{ext or '未知'}（支持 {', '.join(sorted(ALLOWED_EXTENSIONS))}）")

    dest = Path(settings.uploads_path) / f"{doc_id}{ext}"
    limit = settings.max_upload_mb * 1024 * 1024
    digest = hashlib.sha256()
    size = 0

    try:
        with dest.open("wb") as fh:
            while True:
                block = await file.read(_BLOCK)
                if not block:
                    break
                size += len(block)
                if size > limit:
                    raise UploadError(f"文件超过 {settings.max_upload_mb}MB 限制")
                digest.update(block)
                fh.write(block)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    if size == 0:
        dest.unlink(missing_ok=True)
        raise UploadError("空文件")

    return {
        "filename": Path(original).name,
        "ext": ext,
        "mime": file.content_type or "",
        "size_bytes": size,
        "sha256": digest.hexdigest(),
        "stored_path": str(dest),
    }


def remove_stored_file(stored_path: str) -> None:
    try:
        Path(stored_path).unlink(missing_ok=True)
    except OSError:
        pass
