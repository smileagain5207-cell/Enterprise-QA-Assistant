"""文档上传、列表、删除、重建索引。"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from pydantic import BaseModel

from ..acl import can_manage, visibility_sql
from ..audit import record as audit_record
from ..config import settings
from ..errors import public_message, request_id_of
from ..security import get_current_user
from ..storage import ALLOWED_EXTENSIONS, UploadError, remove_stored_file, save_upload

router = APIRouter(prefix="/api/documents", tags=["documents"])
log = logging.getLogger(__name__)


def _is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


async def _load_visible_doc(pool, doc_id, user: dict) -> dict:
    """按 ACL 加载文档，不可见或不存在一律返 404（不区分，避免探测存在性）。"""
    row = await pool.fetchrow(
        f"SELECT * FROM documents d WHERE d.id = $1 AND {visibility_sql('$2', '$3', '$4')}",
        doc_id,
        _is_admin(user),
        user["id"],
        user.get("department") or "default",
    )
    return row


class DocumentOut(BaseModel):
    id: uuid.UUID
    filename: str
    ext: str
    size_bytes: int
    status: str
    stage: str
    progress: int
    error: str | None
    page_count: int
    char_count: int
    chunk_count: int
    parser: str | None
    department: str | None = None
    classification: int | None = None
    uploader: str | None = None
    can_manage: bool = False
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row, user: dict | None = None) -> DocumentOut:
        return cls(
            id=row["id"],
            filename=row["filename"],
            ext=row["ext"],
            size_bytes=row["size_bytes"],
            status=row["status"],
            stage=row["stage"],
            progress=row["progress"],
            # error 可能含上游/内部细节：仅上传者与管理员可见
            error=row["error"] if (user and can_manage(row, user)) else None,
            page_count=row["page_count"],
            char_count=row["char_count"],
            chunk_count=row["chunk_count"],
            parser=row["parser"],
            department=row.get("department") or "default",
            classification=row.get("classification", 1),
            uploader=row.get("uploader_email"),
            can_manage=can_manage(row, user) if user else False,
            created_at=row["created_at"].isoformat(),
            updated_at=row["updated_at"].isoformat(),
        )


@router.get("", response_model=list[DocumentOut])
async def list_documents(
    request: Request,
    keyword: str = "",
    doc_status: str = "",
    limit: int = 200,
    user: dict = Depends(get_current_user),
) -> list[DocumentOut]:
    # ACL：管理员或满足可见性（公开 / 本部门 / 仅上传者）
    sql = (
        "SELECT d.*, u.display_name AS uploader_email FROM documents d "
        "LEFT JOIN users u ON u.id = d.uploaded_by "
        f"WHERE {visibility_sql()}"
    )
    args: list = [_is_admin(user), user["id"], user.get("department") or "default"]
    if keyword.strip():
        args.append(f"%{keyword.strip()}%")
        sql += f" AND d.filename ILIKE ${len(args)}"
    if doc_status.strip():
        args.append(doc_status.strip())
        sql += f" AND d.status = ${len(args)}"
    args.append(min(max(limit, 1), 500))
    sql += f" ORDER BY d.created_at DESC LIMIT ${len(args)}"

    rows = await request.app.state.pool.fetch(sql, *args)
    return [DocumentOut.from_row(r, user) for r in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
async def upload_documents(
    request: Request,
    files: list[UploadFile] = File(...),
    classification: int = Form(1),
    department: str = Form(""),
    user: dict = Depends(get_current_user),
) -> dict:
    if not files:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有收到文件")
    if len(files) > settings.max_files_per_request:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"单次最多上传 {settings.max_files_per_request} 个文件"
        )
    if classification not in (1, 2, 3):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "可见范围只能是 1(全公司)/2(本部门)/3(仅自己)")
    # 部门字段只有管理员可指定，普通用户锁定为本人部门（防止传参把自己塞进别的部门看机密）
    doc_department = (department or user.get("department") or "default") if _is_admin(user) else (user.get("department") or "default")

    pool = request.app.state.pool
    arq = request.app.state.arq
    results: list[dict] = []

    # ---- 配额：先算当前用户已占用，再决定本批能不能继续 ----
    # 目的：防止少数人把磁盘/对象存储塔满（塔满后所有人上传都会失败）。
    quota_bytes = settings.user_storage_quota_mb * 1024 * 1024
    used = 0
    if quota_bytes > 0:
        used = await pool.fetchval(
            "SELECT COALESCE(sum(size_bytes), 0) FROM documents WHERE uploaded_by = $1",
            user["id"],
        )

    for upload in files:
        doc_id = uuid.uuid4()
        try:
            meta = await save_upload(upload, doc_id)
        except UploadError as exc:
            results.append({"filename": upload.filename, "ok": False, "message": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001
            # 内部异常（磁盘/OS 错误，可能含路径）只进日志，不外发
            rid = request_id_of(request)
            log.exception("[%s] 上传保存失败", rid)
            results.append(
                {"filename": upload.filename, "ok": False, "message": public_message(exc), "request_id": rid}
            )
            continue

        # 相同内容已成功入库且对当前用户可见 → 跳过并复用
        # （去重只比对用户可见范围内的文档，否则会泄露“存在同名机密文档”的事实）
        existing = await pool.fetchrow(
            f"SELECT d.id, d.filename, d.status FROM documents d "
            f"WHERE d.sha256 = $1 AND d.status = 'ready' AND {visibility_sql('$2', '$3', '$4')} LIMIT 1",
            meta["sha256"],
            _is_admin(user),
            user["id"],
            user.get("department") or "default",
        )
        if existing is not None:
            remove_stored_file(meta["stored_path"])
            results.append(
                {
                    "filename": meta["filename"],
                    "ok": True,
                    "duplicate": True,
                    "doc_id": str(existing["id"]),
                    "message": f"内容与《{existing['filename']}》重复，已跳过",
                }
            )
            continue

        if quota_bytes > 0 and used + meta["size_bytes"] > quota_bytes:
            remove_stored_file(meta["stored_path"])
            results.append(
                {
                    "filename": meta["filename"],
                    "ok": False,
                    "message": (
                        f"存储配额不足：已用 {used // (1024 * 1024)}MB / 上限 "
                        f"{settings.user_storage_quota_mb}MB"
                    ),
                }
            )
            continue
        used += meta["size_bytes"]

        await pool.execute(
            """
            INSERT INTO documents (id, filename, ext, mime, size_bytes, sha256, stored_path,
                                   status, stage, progress, uploaded_by, department, classification)
            VALUES ($1, $2, $3, $4, $5, $6, $7, 'queued', '排队中', 0, $8, $9, $10)
            """,
            doc_id,
            meta["filename"],
            meta["ext"],
            meta["mime"],
            meta["size_bytes"],
            meta["sha256"],
            meta["stored_path"],
            user["id"],
            doc_department,
            classification,
        )
        await arq.enqueue_job("process_document", str(doc_id), _job_id=f"doc:{doc_id}")
        await audit_record(
            pool, action="upload", request=request, actor=user, target_type="document",
            target_id=doc_id,
            detail={"filename": meta["filename"], "size_bytes": meta["size_bytes"],
                    "classification": classification, "department": doc_department},
        )
        results.append({"filename": meta["filename"], "ok": True, "doc_id": str(doc_id), "message": "已入队"})

    return {"results": results}


@router.get("/meta/supported")
async def supported(user: dict = Depends(get_current_user)) -> dict:
    return {
        "extensions": sorted(ALLOWED_EXTENSIONS),
        "max_upload_mb": settings.max_upload_mb,
        "max_files_per_request": settings.max_files_per_request,
    }


@router.get("/{doc_id}", response_model=DocumentOut)
async def get_document(doc_id: uuid.UUID, request: Request, user: dict = Depends(get_current_user)) -> DocumentOut:
    row = await _load_visible_doc(request.app.state.pool, doc_id, user)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    return DocumentOut.from_row(row, user)


@router.get("/{doc_id}/chunks")
async def get_chunks(
    doc_id: uuid.UUID,
    request: Request,
    page: int = 1,
    page_size: int = 20,
    user: dict = Depends(get_current_user),
) -> dict:
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    pool = request.app.state.pool
    if await _load_visible_doc(pool, doc_id, user) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    total = await pool.fetchval("SELECT count(*) FROM chunks WHERE doc_id = $1", doc_id)
    rows = await pool.fetch(
        "SELECT id, seq, heading, content, page_from, page_to FROM chunks "
        "WHERE doc_id = $1 ORDER BY seq OFFSET $2 LIMIT $3",
        doc_id,
        (page - 1) * page_size,
        page_size,
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": r["id"],
                "seq": r["seq"],
                "heading": r["heading"],
                "content": r["content"],
                "page_from": r["page_from"],
                "page_to": r["page_to"],
            }
            for r in rows
        ],
    }


@router.post("/{doc_id}/reindex", status_code=status.HTTP_202_ACCEPTED)
async def reindex_document(doc_id: uuid.UUID, request: Request, user: dict = Depends(get_current_user)) -> dict:
    pool = request.app.state.pool
    row = await _load_visible_doc(pool, doc_id, user)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    if not can_manage(row, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有上传者或管理员可以重建该文档")

    active = ("queued", "parsing", "chunking", "embedding")
    if row["status"] in active:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"文档正在处理中（{row['status']}），请等当前任务结束后再试"
        )

    # 关键：job id 必须带唯一后缀。ARQ 对同 id 的任务会直接忽略（包括已完成但还未过期的），
    # 若用固定的 doc:{id}，一小时内重复重建会静默失效，文档永远卡在 queued。
    job = await request.app.state.arq.enqueue_job(
        "process_document", str(doc_id), _job_id=f"doc:{doc_id}:{uuid.uuid4().hex[:8]}"
    )
    if job is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "任务队列中已有相同任务，请稍后查看进度")

    await pool.execute(
        "UPDATE documents SET status='queued', stage='排队中', progress=0, error=NULL, updated_at=now() "
        "WHERE id = $1",
        doc_id,
    )
    return {"ok": True, "doc_id": str(doc_id), "job_id": job.job_id}


@router.delete("/{doc_id}")
async def delete_document(doc_id: uuid.UUID, request: Request, user: dict = Depends(get_current_user)) -> dict:
    """移到回收站（软删除）。文件与 chunks 全部保留，可随时恢复。"""
    pool = request.app.state.pool
    row = await _load_visible_doc(pool, doc_id, user)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    if not can_manage(row, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有上传者或管理员可以删除该文档")
    await pool.execute(
        "UPDATE documents SET deleted_at = now(), deleted_by = $2, updated_at = now() WHERE id = $1",
        doc_id,
        user["id"],
    )
    # 文档集合变了，检索缓存必须立即失效（否则还能搜到已删文档的片段）
    from ..rag.search import invalidate_cache

    await invalidate_cache()
    await audit_record(
        pool, action="delete", request=request, actor=user, target_type="document",
        target_id=doc_id, detail={"filename": row["filename"], "soft": True},
    )
    return {
        "ok": True,
        "message": (
            f"《{row['filename']}》已移到回收站，可在 {settings.trash_retention_days} 天内恢复"
        ),
    }


@router.get("/trash/list", response_model=list[DocumentOut])
async def list_trash(
    request: Request, user: dict = Depends(get_current_user)
) -> list[DocumentOut]:
    """回收站：普通用户只看自己删的，管理员看全部。"""
    pool = request.app.state.pool
    args: list = []
    sql = (
        "SELECT d.*, u.display_name AS uploader_email FROM documents d "
        "LEFT JOIN users u ON u.id = d.uploaded_by "
        "WHERE d.deleted_at IS NOT NULL"
    )
    if not _is_admin(user):
        args.append(user["id"])
        sql += f" AND d.uploaded_by = ${len(args)}"
    sql += " ORDER BY d.deleted_at DESC LIMIT 500"
    rows = await pool.fetch(sql, *args)
    return [DocumentOut.from_row(r, user) for r in rows]


@router.post("/{doc_id}/restore")
async def restore_document(doc_id: uuid.UUID, request: Request, user: dict = Depends(get_current_user)) -> dict:
    """从回收站恢复。chunks 从未删除，恢复即可搜，无需重建索引。"""
    pool = request.app.state.pool
    row = await pool.fetchrow("SELECT * FROM documents WHERE id = $1", doc_id)
    if row is None or row["deleted_at"] is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "回收站里没有该文档")
    if not can_manage(row, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有上传者或管理员可以恢复该文档")
    await pool.execute(
        "UPDATE documents SET deleted_at = NULL, deleted_by = NULL, updated_at = now() WHERE id = $1",
        doc_id,
    )
    from ..rag.search import invalidate_cache

    await invalidate_cache()
    await audit_record(
        pool, action="restore", request=request, actor=user, target_type="document",
        target_id=doc_id, detail={"filename": row["filename"]},
    )
    return {"ok": True, "message": f"《{row['filename']}》已恢复"}


@router.delete("/{doc_id}/purge")
async def purge_document(doc_id: uuid.UUID, request: Request, user: dict = Depends(get_current_user)) -> dict:
    """彻底删除（不可恢复）：只能对回收站里的文档执行，防止误操作直接连累未删除的文档。"""
    pool = request.app.state.pool
    row = await pool.fetchrow("SELECT * FROM documents WHERE id = $1", doc_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    if row["deleted_at"] is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "请先移到回收站再彻底删除")
    if not can_manage(row, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有上传者或管理员可以彻底删除该文档")
    await pool.execute("DELETE FROM documents WHERE id = $1", doc_id)  # chunks 由 CASCADE 清
    remove_stored_file(row["stored_path"])
    from ..rag.search import invalidate_cache

    await invalidate_cache()
    await audit_record(
        pool, action="purge", request=request, actor=user, target_type="document",
        target_id=doc_id, detail={"filename": row["filename"], "soft": False},
    )
    return {"ok": True}
