"""上传文件落盘（流式 + sha256 校验 + 类型嗅探）与存储后端抽象。

存储后端两种：
  * local：写本地目录（默认，挂 appdata 卷）
  * s3   ：写对象存储（MinIO / AWS S3 / 阿里 OSS 的 S3 兼容接口）

为什么要有抽象：单机部署用卷最省事，但多副本部署时本地卷无法共享
（api-1 传的文件 api-2 读不到），这时必须换成对象存储。
切换只改 STORAGE_BACKEND，不动业务代码。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from abc import ABC, abstractmethod
from pathlib import Path

from fastapi import UploadFile

from .config import settings

log = logging.getLogger(__name__)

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
    # 图片：运价单/报价单经常以截图形式发过来，走视觉模型通道
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".htm",
    ".json",
}

_BLOCK = 1024 * 1024


class UploadError(ValueError):
    pass


# ---------------------------------------------------------------- 类型嗅探
# 为什么不能只信扩展名：用户可以把 exe 改名成 .pdf 传上来，解析器会崩；
# 更糟的是如果不解析、直接提供下载，就成了任意文件托管。
# 这里只做「魔数 vs 扩展名」一致性校验，成本极低，能挡掉绝大多数误传/恶意改名。
_MAGIC: list[tuple[bytes, set[str]]] = [
    (b"%PDF-", {".pdf"}),
    # OOXML（docx/xlsx/pptx）本质是 zip
    (b"PK\x03\x04", {".docx", ".xlsx", ".pptx"}),
    # 老 Office 二进制格式（OLE 复合文档）
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", {".doc", ".xls", ".ppt"}),
    # 图片：运价单常以截图形式上传，走视觉模型通道
    (b"\x89PNG\r\n\x1a\n", {".png"}),
    (b"\xff\xd8\xff", {".jpg", ".jpeg"}),
    (b"GIF87a", {".gif"}),
    (b"GIF89a", {".gif"}),
    (b"BM", {".bmp"}),
]

# RIFF 容器（webp）单独判：前 4 字节 RIFF，8-12 字节是 WEBP
_RIFF_WEBP = (b"RIFF", b"WEBP")

# 这些扩展名允许是纯文本，不强制魔数（但要能按 utf-8 解码）
_TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".html", ".htm", ".json"}


def sniff_problem(head: bytes, ext: str) -> str | None:
    """返回问题描述；None 表示通过了嗅探。"""
    if not head:
        return "文件为空"
    # webp：RIFF....WEBP
    if head.startswith(_RIFF_WEBP[0]) and head[8:12] == _RIFF_WEBP[1]:
        return None if ext == ".webp" else f"文件内容与扩展名 {ext} 不符（检测到 .webp）"
    for magic, exts in _MAGIC:
        if head.startswith(magic):
            if ext in exts:
                return None
            # 魔数是 zip 但扩展名是 .pdf 之类的明显改名
            return f"文件内容与扩展名 {ext} 不符（检测到 {exts.pop() if exts else '二进制'} 类型）"
    # 没命中任何二进制魔数：只允许文本类扩展名
    if ext in _TEXT_EXTS:
        # 先查 NUL 字节：含 NUL 基本可以判定为二进制（早期把这段写在
        # decode 的 except 分支里，是死代码——NUL 本身是合法 UTF-8，永远不会进 except）。
        if b"\x00" in head:
            return f"文件内容不是文本（含 NUL 字节），与扩展名 {ext} 不符"
        try:
            head.decode("utf-8")
        except UnicodeDecodeError:
            # 允许恰好截断在多字节字符中间，其余情况当二进制
            log.debug("文本头无法按 UTF-8 解码（可能是截断），放行交由解析器判断")
        return None
    return f"文件内容与扩展名 {ext} 不符（不是有效的 {ext} 文件）"


# ---------------------------------------------------------------- 存储后端
class Storage(ABC):
    @abstractmethod
    async def put(self, file: UploadFile, doc_id: uuid.UUID, ext: str) -> dict: ...

    @abstractmethod
    def delete(self, stored_path: str) -> None: ...

    @abstractmethod
    def local_path(self, stored_path: str) -> str:
        """解析器需要一个可读的本地路径；S3 后端会先下载到临时目录。"""

    @abstractmethod
    def open_path(self, stored_path: str) -> str:
        """返回可用于解析的路径（S3 需先落地）。"""


class LocalStorage(Storage):
    async def put(self, file: UploadFile, doc_id: uuid.UUID, ext: str) -> dict:
        dest = Path(settings.uploads_path) / f"{doc_id}{ext}"
        limit = settings.max_upload_mb * 1024 * 1024
        digest = hashlib.sha256()
        size = 0
        head = b""

        try:
            with dest.open("wb") as fh:
                while True:
                    block = await file.read(_BLOCK)
                    if not block:
                        break
                    if not head:
                        head = block[:32]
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

        problem = sniff_problem(head, ext)
        if problem:
            dest.unlink(missing_ok=True)
            raise UploadError(problem)

        return {
            "filename": Path(file.filename or "unnamed").name,
            "ext": ext,
            "mime": file.content_type or "",
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "stored_path": str(dest),
        }

    def delete(self, stored_path: str) -> None:
        try:
            Path(stored_path).unlink(missing_ok=True)
        except OSError:
            pass

    def local_path(self, stored_path: str) -> str:
        return stored_path

    def open_path(self, stored_path: str) -> str:
        return stored_path


class S3Storage(Storage):
    """S3 兼容对象存储。key 直接用 hash 前缀分桶，避免单目录下文件过多。"""

    def __init__(self) -> None:
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:  # pragma: no cover
            raise UploadError("未安装 boto3，无法使用 S3 存储后端") from exc

        self._bucket = settings.s3_bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint or None,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            region_name=settings.s3_region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except Exception:  # noqa: BLE001
            try:
                self._client.create_bucket(Bucket=self._bucket)
                log.info("已创建 S3 bucket：%s", self._bucket)
            except Exception as exc:  # noqa: BLE001
                log.error("创建 S3 bucket 失败：%s", exc)

    def _key(self, doc_id: uuid.UUID, ext: str) -> str:
        sid = str(doc_id)
        return f"docs/{sid[:2]}/{sid}{ext}"

    async def put(self, file: UploadFile, doc_id: uuid.UUID, ext: str) -> dict:
        import asyncio
        import tempfile

        limit = settings.max_upload_mb * 1024 * 1024
        digest = hashlib.sha256()
        size = 0
        head = b""

        tmp = Path(tempfile.gettempdir()) / f"up-{doc_id}{ext}"
        try:
            with tmp.open("wb") as fh:
                while True:
                    block = await file.read(_BLOCK)
                    if not block:
                        break
                    if not head:
                        head = block[:32]
                    size += len(block)
                    if size > limit:
                        raise UploadError(f"文件超过 {settings.max_upload_mb}MB 限制")
                    digest.update(block)
                    fh.write(block)
        finally:
            await file.close()

        if size == 0:
            tmp.unlink(missing_ok=True)
            raise UploadError("空文件")
        problem = sniff_problem(head, ext)
        if problem:
            tmp.unlink(missing_ok=True)
            raise UploadError(problem)

        key = self._key(doc_id, ext)
        try:
            await asyncio.to_thread(
                self._client.upload_file,
                str(tmp),
                self._bucket,
                key,
                ExtraArgs={"ContentType": file.content_type or "application/octet-stream"},
            )
        finally:
            tmp.unlink(missing_ok=True)

        return {
            "filename": Path(file.filename or "unnamed").name,
            "ext": ext,
            "mime": file.content_type or "",
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            # 统一用 s3://bucket/key 标记，业务侧不用关心后端
            "stored_path": f"s3://{self._bucket}/{key}",
        }

    def _split(self, stored_path: str) -> tuple[str, str]:
        if not stored_path.startswith("s3://"):
            raise UploadError("不是 S3 路径")
        rest = stored_path[len("s3://") :]
        bucket, _, key = rest.partition("/")
        return bucket, key

    def delete(self, stored_path: str) -> None:
        try:
            bucket, key = self._split(stored_path)
            self._client.delete_object(Bucket=bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            log.warning("删除 S3 对象失败：%s", exc)

    def local_path(self, stored_path: str) -> str:
        return self.open_path(stored_path)

    def open_path(self, stored_path: str) -> str:
        """下载到临时文件供解析器读（markitdown/PyMuPDF 只认本地路径）。"""
        import tempfile

        bucket, key = self._split(stored_path)
        suffix = Path(key).suffix
        tmp = Path(tempfile.gettempdir()) / f"dl-{uuid.uuid4().hex}{suffix}"
        self._client.download_file(bucket, key, str(tmp))
        return str(tmp)


_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        _storage = S3Storage() if settings.storage_backend == "s3" else LocalStorage()
        log.info("存储后端：%s", settings.storage_backend)
    return _storage


def reset_storage() -> None:
    global _storage
    _storage = None


async def save_upload(file: UploadFile, doc_id: uuid.UUID) -> dict:
    """把上传流写进存储后端，返回落盘信息（含内容嗅探校验）。"""
    original = file.filename or "unnamed"
    ext = Path(original).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise UploadError(
            f"不支持的文件类型：{ext or '未知'}（支持 {', '.join(sorted(ALLOWED_EXTENSIONS))}）"
        )
    return await get_storage().put(file, doc_id, ext)


def remove_stored_file(stored_path: str) -> None:
    try:
        get_storage().delete(stored_path)
    except Exception:  # noqa: BLE001
        log.debug("删除存储对象失败", exc_info=True)


def resolve_path(stored_path: str) -> str:
    """给解析器用的可读路径（S3 会先下载到临时目录）。"""
    return get_storage().open_path(stored_path)
