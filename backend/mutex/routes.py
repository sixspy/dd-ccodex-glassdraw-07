from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from backend.identity.routes import _require_session
from backend.mutex.locks import list_slot_chronicle, release_slot_lock, try_acquire_slot_lock

router = APIRouter(prefix="/mutex", tags=["mutex"])


class SlotLockBody(BaseModel):
    # glassdraw-07 的争用窑位编码为 K3（两位），不能用 min_length=3 把夹具挡在门外。
    slot_code: str = Field(min_length=1, max_length=16)
    ttl_seconds: int = Field(default=120, ge=30, le=600)


@router.post("/slot/acquire")
def acquire_slot(body: SlotLockBody, authorization: str | None = Header(default=None)) -> dict:
    session = _require_session(authorization)
    result = try_acquire_slot_lock(body.slot_code, session["username"], body.ttl_seconds)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("reason", "占用失败"))
    return result


@router.post("/slot/release")
def release_slot(body: SlotLockBody, authorization: str | None = Header(default=None)) -> dict:
    session = _require_session(authorization)
    result = release_slot_lock(body.slot_code, session["username"])
    if not result.get("ok"):
        raise HTTPException(status_code=403, detail=result.get("reason", "释放失败"))
    return result


@router.get("/slot/chronicle")
def slot_chronicle(
    slot_code: str = Query(..., min_length=1, max_length=16),
    authorization: str | None = Header(default=None),
) -> dict:
    """窑位挂牌编年审计：acquired / denied / released 抢占留痕。"""
    _require_session(authorization)
    return {"items": list_slot_chronicle(slot_code)}
