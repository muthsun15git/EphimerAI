"""Documents API: upload, list, search, download and remove indexed files."""

from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.docs.extract import MAX_BYTES, SUPPORTED
from app.docs.service import DocumentError, DocumentService
from app.security.auth import current_user_id

router = APIRouter(prefix="/api/documents", tags=["documents"])


def _docs(request: Request) -> DocumentService:
    return request.app.state.docs


class SearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    top_k: int = Field(default=6, ge=1, le=20)
    source: str | None = None


@router.get("")
async def list_documents(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    return {"documents": await _docs(request).list_docs(user_id), "supported": list(SUPPORTED), "max_mb": MAX_BYTES // 1024 // 1024}


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def upload(
    request: Request, files: list[UploadFile] = File(...), user_id: str = Depends(current_user_id)
) -> dict[str, Any]:
    """Accepts one or more files; indexing continues in the background (poll GET /api/documents)."""
    out, rejected = [], []
    for f in files:
        data = await f.read(MAX_BYTES + 1)
        name = f.filename or "document"
        if len(data) > MAX_BYTES:
            rejected.append({"title": name, "error": f"Larger than {MAX_BYTES // 1024 // 1024} MB."})
        elif not name.lower().endswith(SUPPORTED):
            rejected.append({"title": name, "error": f"Unsupported type. Supported: {', '.join(SUPPORTED)}."})
        else:
            out.append(await _docs(request).add(user_id, name, data))
    return {"documents": out, "rejected": rejected}


@router.post("/search")
async def search(body: SearchIn, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    try:
        passages = await _docs(request).search(user_id, body.query, top_k=body.top_k, source=body.source)
    except DocumentError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return {"passages": [{**p.public(), "text": p.text, "score": round(p.score, 3)} for p in passages]}


@router.post("/{doc_id}/reindex")
async def reindex(doc_id: str, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    try:
        return await _docs(request).reindex(user_id, doc_id)
    except DocumentError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.get("/{doc_id}/download")
async def download(doc_id: str, request: Request, user_id: str = Depends(current_user_id)) -> Response:
    found = await _docs(request).original(user_id, doc_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found.")
    title, data = found
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{title.replace(chr(34), "")}"'})


@router.delete("/{doc_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete(doc_id: str, request: Request, user_id: str = Depends(current_user_id)) -> None:
    if not await _docs(request).delete(user_id, doc_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found.")
