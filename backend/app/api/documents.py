"""文档上传、列表、删除、重建索引。"""

from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from pydantic import BaseModel

from ..config import settings
from ..security import get_current_user
from ..storage import ALLOWED_EXTENSIONS, UploadError, remove_stored_file, save_upload

router = APIRouter(prefix="/api/documents", tags=["documents"])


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
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row) -> "DocumentOut":
        return cls(
            id=row["id"],
            filename=row["filename"],
            ext=row["ext"],
            size_bytes=row["size_bytes"],
            status=row["status"],
            stage=row["stage"],
            progress=row["progress"],
            error=row["error"],
            page_count=row["page_count"],
            char_count=row["char_count"],
            chunk_count=row["chunk_count"],
            parser=row["parser"],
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
    sql = "SELECT * FROM documents WHERE 1 = 1"
    args: list = []
    if keyword.strip():
        args.append(f"%{keyword.strip()}%")
        sql += f" AND filename ILIKE ${len(args)}"
    if doc_status.strip():
        args.append(doc_status.strip())
        sql += f" AND status = ${len(args)}"
    args.append(min(max(limit, 1), 500))
    sql += f" ORDER BY created_at DESC LIMIT ${len(args)}"

    rows = await request.app.state.pool.fetch(sql, *args)
    return [DocumentOut.from_row(r) for r in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
async def upload_documents(
    request: Request,
    files: list[UploadFile] = File(...),
    user: dict = Depends(get_current_user),
) -> dict:
    if not files:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有收到文件")
    if len(files) > settings.max_files_per_request:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"单次最多上传 {settings.max_files_per_request} 个文件"
        )

    pool = request.app.state.pool
    arq = request.app.state.arq
    results: list[dict] = []

    for upload in files:
        doc_id = uuid.uuid4()
        try:
            meta = await save_upload(upload, doc_id)
        except UploadError as exc:
            results.append({"filename": upload.filename, "ok": False, "message": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001
            results.append({"filename": upload.filename, "ok": False, "message": f"保存失败：{exc}"})
            continue

        # 相同内容已成功入库 → 跳过并复用
        existing = await pool.fetchrow(
            "SELECT id, filename, status FROM documents WHERE sha256 = $1 AND status = 'ready' LIMIT 1",
            meta["sha256"],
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

        await pool.execute(
            """
            INSERT INTO documents (id, filename, ext, mime, size_bytes, sha256, stored_path,
                                   status, stage, progress, uploaded_by)
            VALUES ($1, $2, $3, $4, $5, $6, $7, 'queued', '排队中', 0, $8)
            """,
            doc_id,
            meta["filename"],
            meta["ext"],
            meta["mime"],
            meta["size_bytes"],
            meta["sha256"],
            meta["stored_path"],
            user["id"],
        )
        await arq.enqueue_job("process_document", str(doc_id), _job_id=f"doc:{doc_id}")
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
    row = await request.app.state.pool.fetchrow("SELECT * FROM documents WHERE id = $1", doc_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    return DocumentOut.from_row(row)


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
    row = await pool.fetchrow("SELECT id, status FROM documents WHERE id = $1", doc_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")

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
    pool = request.app.state.pool
    row = await pool.fetchrow("SELECT stored_path FROM documents WHERE id = $1", doc_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    # chunks 由外键 ON DELETE CASCADE 清理
    await pool.execute("DELETE FROM documents WHERE id = $1", doc_id)
    remove_stored_file(row["stored_path"])
    return {"ok": True}
