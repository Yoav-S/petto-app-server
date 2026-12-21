"""Lost & Found reports for pet owners, plus Ragly admin moderation."""

from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, Depends, Query
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import settings
from app.core.database import get_database
from app.core.errors import ErrorCode, raise_api_error
from app.core.utils import is_valid_object_id
from app.middleware.auth import get_current_user
from app.models.lost_found import (
    LostFoundOut,
    LostFoundPage,
    LostFoundStatusWrite,
    LostFoundWrite,
)

router = APIRouter(tags=["lost-found"])
admin_router = APIRouter(tags=["admin-lost-found"])

PAGE_SIZE = 20


def _require_admin(current_user: dict) -> None:
    if not settings.is_ragly_admin(current_user.get("email")):
        raise_api_error(403, ErrorCode.UNAUTHORIZED)


def _out(doc: dict, uid: str, *, include_phone: bool) -> LostFoundOut:
    photos = [url for url in (doc.get("photos") or []) if isinstance(url, str) and url.startswith("https://")]
    return LostFoundOut(
        id=str(doc["_id"]),
        kind=doc.get("kind") if doc.get("kind") in {"lost", "found"} else "lost",
        pet_type=doc.get("pet_type") if doc.get("pet_type") in {"dog", "cat"} else "dog",
        photos=photos[:5],
        pet_name=str(doc.get("pet_name") or ""),
        description=str(doc.get("description") or ""),
        place_label=str(doc.get("place_label") or ""),
        latitude=doc.get("latitude") if isinstance(doc.get("latitude"), (int, float)) else None,
        longitude=doc.get("longitude") if isinstance(doc.get("longitude"), (int, float)) else None,
        seen_at=doc.get("seen_at") if isinstance(doc.get("seen_at"), datetime) else None,
        contact_name=str(doc.get("contact_name") or ""),
        contact_phone=str(doc.get("contact_phone") or "") if include_phone else "",
        status=doc.get("status") if doc.get("status") in {"open", "resolved", "hidden"} else "open",
        created_at=doc.get("created_at") if isinstance(doc.get("created_at"), datetime) else datetime.now(timezone.utc),
        is_mine=str(doc.get("author_uid") or "") == uid,
    )


def _complete(body: LostFoundWrite) -> None:
    if not body.photos or not body.description or not body.place_label or not body.contact_name or not body.contact_phone:
        raise_api_error(400, ErrorCode.LOST_FOUND_INVALID)
    if body.kind == "lost" and not body.pet_name:
        raise_api_error(400, ErrorCode.LOST_FOUND_INVALID)
    if body.seen_at is None:
        raise_api_error(400, ErrorCode.LOST_FOUND_INVALID)


async def _report_or_404(db: AsyncIOMotorDatabase, report_id: str) -> dict:
    if not is_valid_object_id(report_id):
        raise_api_error(404, ErrorCode.NOT_FOUND)
    doc = await db.lost_found_reports.find_one({"_id": ObjectId(report_id)})
    if not doc:
        raise_api_error(404, ErrorCode.NOT_FOUND)
    return doc


@router.get("/lost-found", response_model=LostFoundPage)
async def list_reports(
    kind: str | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=PAGE_SIZE, ge=1, le=50),
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    uid = current_user["uid"]
    query: dict = {
        "$or": [
            {"status": "open"},
            {"author_uid": uid, "status": {"$in": ["open", "resolved"]}},
        ]
    }
    if kind in {"lost", "found"}:
        query["kind"] = kind
    rows = await db.lost_found_reports.find(query).sort("created_at", -1).skip(offset).limit(limit + 1).to_list(limit + 1)
    return LostFoundPage(
        items=[_out(row, uid, include_phone=False) for row in rows[:limit]],
        has_more=len(rows) > limit,
    )


@router.get("/lost-found/mine", response_model=LostFoundPage)
async def my_reports(
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    uid = current_user["uid"]
    rows = await db.lost_found_reports.find({"author_uid": uid, "status": {"$ne": "hidden"}}).sort("created_at", -1).to_list(100)
    return LostFoundPage(items=[_out(row, uid, include_phone=True) for row in rows], has_more=False)


@router.post("/lost-found", response_model=LostFoundOut, status_code=201)
async def create_report(
    body: LostFoundWrite,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    _complete(body)
    now = datetime.now(timezone.utc)
    doc = {
        **body.model_dump(),
        "author_uid": current_user["uid"],
        "status": "open",
        "created_at": now,
        "updated_at": now,
    }
    result = await db.lost_found_reports.insert_one(doc)
    doc["_id"] = result.inserted_id
    return _out(doc, current_user["uid"], include_phone=True)


@router.get("/lost-found/{report_id}", response_model=LostFoundOut)
async def get_report(
    report_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    doc = await _report_or_404(db, report_id)
    uid = current_user["uid"]
    admin = settings.is_ragly_admin(current_user.get("email"))
    if doc.get("status") == "hidden" and not admin and str(doc.get("author_uid") or "") != uid:
        raise_api_error(404, ErrorCode.NOT_FOUND)
    return _out(doc, uid, include_phone=True)


@router.patch("/lost-found/{report_id}/status", response_model=LostFoundOut)
async def set_status(
    report_id: str,
    body: LostFoundStatusWrite,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    doc = await _report_or_404(db, report_id)
    uid = current_user["uid"]
    if str(doc.get("author_uid") or "") != uid:
        raise_api_error(403, ErrorCode.UNAUTHORIZED)
    await db.lost_found_reports.update_one(
        {"_id": doc["_id"]},
        {"$set": {"status": body.status, "updated_at": datetime.now(timezone.utc)}},
    )
    doc["status"] = body.status
    return _out(doc, uid, include_phone=True)


@router.delete("/lost-found/{report_id}", status_code=204)
async def delete_report(
    report_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    doc = await _report_or_404(db, report_id)
    if str(doc.get("author_uid") or "") != current_user["uid"]:
        raise_api_error(403, ErrorCode.UNAUTHORIZED)
    await db.lost_found_reports.delete_one({"_id": doc["_id"]})
    return None


@admin_router.get("/admin/lost-found", response_model=LostFoundPage)
async def admin_list(
    status: str | None = None,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    _require_admin(current_user)
    query: dict = {}
    if status in {"open", "resolved", "hidden"}:
        query["status"] = status
    rows = await db.lost_found_reports.find(query).sort("created_at", -1).to_list(200)
    uid = current_user["uid"]
    return LostFoundPage(items=[_out(row, uid, include_phone=True) for row in rows], has_more=False)


@admin_router.post("/admin/lost-found/{report_id}/hide", response_model=LostFoundOut)
async def admin_hide(
    report_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    _require_admin(current_user)
    doc = await _report_or_404(db, report_id)
    await db.lost_found_reports.update_one(
        {"_id": doc["_id"]},
        {"$set": {"status": "hidden", "updated_at": datetime.now(timezone.utc)}},
    )
    doc["status"] = "hidden"
    return _out(doc, current_user["uid"], include_phone=True)


@admin_router.post("/admin/lost-found/{report_id}/unhide", response_model=LostFoundOut)
async def admin_unhide(
    report_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    _require_admin(current_user)
    doc = await _report_or_404(db, report_id)
    await db.lost_found_reports.update_one(
        {"_id": doc["_id"]},
        {"$set": {"status": "open", "updated_at": datetime.now(timezone.utc)}},
    )
    doc["status"] = "open"
    return _out(doc, current_user["uid"], include_phone=True)


@admin_router.delete("/admin/lost-found/{report_id}", status_code=204)
async def admin_delete(
    report_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    _require_admin(current_user)
    doc = await _report_or_404(db, report_id)
    await db.lost_found_reports.delete_one({"_id": doc["_id"]})
    return None
