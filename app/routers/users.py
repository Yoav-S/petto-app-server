"""
users.py — /users/me endpoints + admin user directory.

POST /users/me  — upsert user on login (idempotent), update last_login_at
GET  /users/me  — return current user profile
GET  /admin/users/* — Ragly admin directory (account fields only)
"""
import logging
import re

from typing import Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ValidationError
from motor.motor_asyncio import AsyncIOMotorDatabase
from datetime import datetime, timezone

from firebase_admin import auth as firebase_auth
from firebase_admin.auth import EmailAlreadyExistsError, UserNotFoundError

from app.core.config import settings
from app.core.database import get_database
from app.core.firebase import delete_auth_user, delete_user_storage_files
from app.core.utils import doc_to_dict
from app.middleware.auth import get_current_user
from app.models.user import (
    AdminUserCounts,
    AdminUserMembership,
    AdminUserOut,
    AdminUserPage,
    EmailChangeConfirm,
    EmailChangeRequest,
    OnboardingProgress,
    UserProfileUpdate,
    UserOut,
    coherent_onboarding,
)
from app.routers.auth import _store_and_send_otp
from app.models.subscription import SubscriptionOut
from app.core.subscription import normalize_subscription

from app.core.errors import ErrorCode, raise_api_error

logger = logging.getLogger("petto")

router = APIRouter(prefix="/users", tags=["users"])
admin_router = APIRouter(tags=["admin-users"])


def _require_admin(current_user: dict) -> str:
    email = (current_user.get("email") or "").strip().lower()
    if not settings.is_ragly_admin(email):
        raise_api_error(403, ErrorCode.UNAUTHORIZED)
    return email


def _infer_auth_provider(decoded_token: dict) -> str:
    sign_in_provider = (
        decoded_token.get("firebase", {}).get("sign_in_provider")
        or decoded_token.get("sign_in_provider")
    )
    if sign_in_provider == "google.com":
        return "google"
    return "email"


def _subscription_out(doc: dict) -> SubscriptionOut:
    return SubscriptionOut(**normalize_subscription(doc.get("subscription")))


def _account_name(doc: dict) -> str | None:
    raw = doc.get("name")
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text or None


def _optional_text(doc: dict, key: str) -> str | None:
    raw = doc.get(key)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text or None


def _onboarding_out(doc: dict, has_pets: bool) -> OnboardingProgress | None:
    """Finished accounts never resume setup. A broken draft is ignored."""
    if has_pets:
        return None
    raw = doc.get("onboarding")
    if not isinstance(raw, dict):
        return None
    try:
        return coherent_onboarding(OnboardingProgress.model_validate(raw))
    except ValidationError:
        return None


def _user_to_out(doc: dict, has_pets: bool = False) -> UserOut:
    data = doc_to_dict(doc)
    return UserOut(
        id=data["id"],
        email=data["email"],
        name=_account_name(doc),
        phone=_optional_text(doc, "phone"),
        photo_url=_optional_text(doc, "photo_url"),
        auth_provider=data.get("auth_provider", "email"),
        email_verified=data.get("email_verified", False),
        created_at=data["created_at"],
        last_login_at=data.get("last_login_at"),
        has_pets=has_pets,
        onboarding=_onboarding_out(doc, has_pets),
        subscription=_subscription_out(doc),
    )


async def _user_has_pets(uid: str, db: AsyncIOMotorDatabase) -> bool:
    """Return True if the user owns at least one pet (post-login routing signal)."""
    pet = await db.pets.find_one({"user_id": uid}, {"_id": 1})
    return pet is not None


@router.post("/me", response_model=UserOut, status_code=200)
async def upsert_user(
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Called after successful Firebase login (email or Google).
    Creates the user document if missing; always updates last_login_at.
    """
    uid = current_user["uid"]
    email = (current_user.get("email") or "").lower().strip()
    auth_provider = _infer_auth_provider(current_user.get("token", {}))
    now = datetime.now(timezone.utc)
    has_pets = await _user_has_pets(uid, db)

    existing = await db.users.find_one({"firebase_uid": uid})
    if existing:
        if existing.get("auth_provider") == "email" and not existing.get("email_verified", False):
            raise_api_error(403, ErrorCode.EMAIL_NOT_VERIFIED)
        await db.users.update_one(
            {"_id": existing["_id"]},
            {"$set": {"last_login_at": now, "updated_at": now}},
        )
        existing["last_login_at"] = now
        return _user_to_out(existing, has_pets)

    # Google (or first-time) handshake — link by email if pending signup exists
    by_email = await db.users.find_one({"email": email}) if email else None
    if by_email:
        email_verified = (
            True
            if auth_provider == "google"
            else by_email.get("email_verified", False)
        )
        if auth_provider == "email" and not email_verified:
            raise_api_error(403, ErrorCode.EMAIL_NOT_VERIFIED)
        await db.users.update_one(
            {"_id": by_email["_id"]},
            {
                "$set": {
                    "firebase_uid": uid,
                    "auth_provider": auth_provider,
                    "email_verified": email_verified,
                    "last_login_at": now,
                    "updated_at": now,
                },
            },
        )
        by_email["firebase_uid"] = uid
        by_email["auth_provider"] = auth_provider
        by_email["last_login_at"] = now
        return _user_to_out(by_email, has_pets)

    doc = {
        "firebase_uid": uid,
        "email": email,
        "auth_provider": auth_provider,
        "email_verified": auth_provider == "google",
        "created_at": now,
        "last_login_at": now,
        "updated_at": now,
        "subscription": {
            "plan": "free",
            "provider": None,
            "product_id": None,
            "expires_at": None,
            "will_renew": False,
            "updated_at": None,
        },
    }
    result = await db.users.insert_one(doc)
    doc["_id"] = result.inserted_id
    return _user_to_out(doc, has_pets)


@router.patch("/me", response_model=UserOut)
async def update_me(
    body: UserProfileUpdate,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Store the account name. Phone and photo update only when the client sends them."""
    uid = current_user["uid"]
    user = await db.users.find_one({"firebase_uid": uid})
    if not user:
        raise HTTPException(status_code=404, detail={"code": ErrorCode.NOT_FOUND.value})
    now = datetime.now(timezone.utc)
    updates: dict = {"name": body.name, "updated_at": now}
    if "phone" in body.model_fields_set:
        updates["phone"] = body.phone
    if "photo_url" in body.model_fields_set:
        updates["photo_url"] = body.photo_url
    await db.users.update_one({"_id": user["_id"]}, {"$set": updates})
    user.update(updates)
    has_pets = await _user_has_pets(uid, db)
    return _user_to_out(user, has_pets)


@router.patch("/me/onboarding", response_model=UserOut)
async def save_onboarding(
    body: OnboardingProgress,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Remember the first-pet step and the answers already given.
    A later login resumes this step. Creating the pet clears it.
    Once a pet exists, the draft is left untouched and not returned.
    """
    uid = current_user["uid"]
    user = await db.users.find_one({"firebase_uid": uid})
    if not user:
        raise HTTPException(status_code=404, detail={"code": ErrorCode.NOT_FOUND.value})
    has_pets = await _user_has_pets(uid, db)
    if has_pets:
        return _user_to_out(user, True)
    progress = coherent_onboarding(body)
    now = datetime.now(timezone.utc)
    stored = progress.model_dump()
    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {"onboarding": stored, "updated_at": now}},
    )
    user["onboarding"] = stored
    return _user_to_out(user, False)


def _normalize_email(value: str) -> str:
    return value.lower().strip()


async def _email_owned_by_someone_else(
    db: AsyncIOMotorDatabase,
    email: str,
    uid: str,
) -> bool:
    other = await db.users.find_one({"email": email})
    if other and other.get("firebase_uid") != uid:
        return True
    try:
        existing = firebase_auth.get_user_by_email(email)
    except UserNotFoundError:
        return False
    return existing.uid != uid


@router.post("/me/email/otp", status_code=200)
async def send_email_change_otp(
    body: EmailChangeRequest,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Send a code to a new email. Nothing on the account changes until it is confirmed."""
    uid = current_user["uid"]
    user = await db.users.find_one({"firebase_uid": uid})
    if not user:
        raise HTTPException(status_code=404, detail={"code": ErrorCode.NOT_FOUND.value})
    email = _normalize_email(str(body.email))
    current = _normalize_email(user.get("email") or "")
    if email == current:
        raise_api_error(400, ErrorCode.NO_FIELDS_TO_UPDATE)
    if await _email_owned_by_someone_else(db, email, uid):
        raise_api_error(409, ErrorCode.EMAIL_IN_USE)
    await _store_and_send_otp(db, email)
    await db.email_otps.update_one(
        {"email": email},
        {"$set": {"purpose": "email_change", "firebase_uid": uid}},
    )
    return {"message": "verification_sent"}


@router.post("/me/email/confirm", response_model=UserOut)
async def confirm_email_change(
    body: EmailChangeConfirm,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Apply the new email only after the OTP matches. Cancel leaves the old email."""
    from app.core.otp import OTP_MAX_ATTEMPTS, verify_otp_code

    uid = current_user["uid"]
    user = await db.users.find_one({"firebase_uid": uid})
    if not user:
        raise HTTPException(status_code=404, detail={"code": ErrorCode.NOT_FOUND.value})
    email = _normalize_email(str(body.email))
    if await _email_owned_by_someone_else(db, email, uid):
        raise_api_error(409, ErrorCode.EMAIL_IN_USE)
    otp_doc = await db.email_otps.find_one({"email": email})
    if (
        not otp_doc
        or otp_doc.get("purpose") != "email_change"
        or otp_doc.get("firebase_uid") != uid
    ):
        raise_api_error(400, ErrorCode.OTP_INVALID)
    if otp_doc.get("attempts", 0) >= OTP_MAX_ATTEMPTS:
        raise_api_error(429, ErrorCode.OTP_TOO_MANY_ATTEMPTS)
    expires_at = otp_doc.get("expires_at")
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at < datetime.now(timezone.utc):
            raise_api_error(400, ErrorCode.OTP_EXPIRED)
    if not verify_otp_code(body.otp, otp_doc["otp_hash"]):
        await db.email_otps.update_one({"email": email}, {"$inc": {"attempts": 1}})
        raise_api_error(400, ErrorCode.OTP_INVALID)
    try:
        firebase_auth.update_user(uid, email=email, email_verified=True)
    except EmailAlreadyExistsError:
        raise_api_error(409, ErrorCode.EMAIL_IN_USE)
    except UserNotFoundError:
        raise_api_error(404, ErrorCode.NOT_FOUND)
    now = datetime.now(timezone.utc)
    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {"email": email, "email_verified": True, "updated_at": now}},
    )
    await db.email_otps.delete_one({"email": email})
    user["email"] = email
    user["email_verified"] = True
    has_pets = await _user_has_pets(uid, db)
    return _user_to_out(user, has_pets)


@router.get("/me", response_model=UserOut)
async def get_me(
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Return the current user's profile."""
    user = await db.users.find_one({"firebase_uid": current_user["uid"]})
    if not user:
        raise HTTPException(status_code=404, detail={"code": ErrorCode.NOT_FOUND.value})
    has_pets = await _user_has_pets(current_user["uid"], db)
    return _user_to_out(user, has_pets)


class BlockedUserOut(BaseModel):
    id: str
    name: str = ""
    photo_url: Optional[str] = None


@router.get("/me/blocks", response_model=list[BlockedUserOut])
async def list_blocked_users(
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """People this user blocked, newest first."""
    rows = await db.user_blocks.find({"user_id": current_user["uid"]}).sort("created_at", -1).to_list(500)
    uids = [row["blocked_uid"] for row in rows if row.get("blocked_uid")]
    people = await db.users.find({"firebase_uid": {"$in": uids}}).to_list(None) if uids else []
    by_uid = {person.get("firebase_uid"): person for person in people}
    out: list[BlockedUserOut] = []
    for row in rows:
        person = by_uid.get(row.get("blocked_uid")) or {}
        photo = person.get("photo_url")
        out.append(
            BlockedUserOut(
                id=str(row["_id"]),
                name=str(person.get("name") or row.get("blocked_name") or ""),
                photo_url=photo if isinstance(photo, str) and photo.startswith("https://") else None,
            )
        )
    return out


@router.delete("/me/blocks/{block_id}", status_code=204)
async def unblock_user(
    block_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    if not ObjectId.is_valid(block_id):
        raise_api_error(404, ErrorCode.NOT_FOUND)
    await db.user_blocks.delete_one({"_id": ObjectId(block_id), "user_id": current_user["uid"]})


@router.delete("/me", status_code=204)
async def delete_me(
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Permanently delete the account and ALL associated data.

    Removal order (data first, auth last so a failure never strands the user
    with an un-loginable account and lingering data):
      1. journal_notes -> journals -> vaccinations -> reminders -> pets
      2. reviews, push_tokens, email_otps, user document
      3. Storage objects under users/{uid}/ (best effort)
      4. Firebase Authentication user
    """
    uid = current_user["uid"]
    user = await db.users.find_one({"firebase_uid": uid})
    email = (user.get("email") if user else None) or (current_user.get("email") or "")
    email = email.lower().strip()

    # 1. Cascade all pet-scoped data.
    pet_ids = [str(doc["_id"]) async for doc in db.pets.find({"user_id": uid}, {"_id": 1})]

    journal_ids = [
        str(doc["_id"])
        async for doc in db.journals.find({"pet_id": {"$in": pet_ids}}, {"_id": 1})
    ] if pet_ids else []

    if journal_ids:
        await db.journal_notes.delete_many({"journal_id": {"$in": journal_ids}})
    if pet_ids:
        await db.journals.delete_many({"pet_id": {"$in": pet_ids}})
        await db.vaccinations.delete_many({"pet_id": {"$in": pet_ids}})
        await db.reminders.delete_many({"pet_id": {"$in": pet_ids}})
        await db.pets.delete_many({"user_id": uid})

    # 2. User-scoped data. Reviews are stored apart from the user document.
    await db.business_reviews.delete_many({"user_id": uid})
    await db.lost_found_reports.delete_many({"author_uid": uid})
    await db.push_tokens.delete_many({"user_id": uid})
    await db.user_blocks.delete_many({"$or": [{"user_id": uid}, {"blocked_uid": uid}]})
    if email:
        await db.email_otps.delete_many({"email": email})
    await db.users.delete_one({"firebase_uid": uid})

    # 3. Uploaded files (best effort — never blocks deletion).
    deleted_files = delete_user_storage_files(uid)
    logger.info("Account deletion uid=%s: removed %d storage objects", uid, deleted_files)

    # 4. Firebase Auth identity (last).
    try:
        delete_auth_user(uid)
    except UserNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.error("Auth user deletion failed for uid=%s: %s", uid, exc)
        raise_api_error(500, ErrorCode.GENERIC)

    return None


def _escape_regex(text: str) -> str:
    return re.escape(text.strip())


async def _team_uids(db: AsyncIOMotorDatabase) -> list[str]:
    rows = await db.business_members.distinct(
        "user_id",
        {"user_id": {"$exists": True, "$nin": [None, ""]}},
    )
    return [str(uid) for uid in rows if isinstance(uid, str) and uid.strip()]


async def _pet_uids(db: AsyncIOMotorDatabase) -> list[str]:
    rows = await db.pets.distinct(
        "user_id",
        {"user_id": {"$exists": True, "$nin": [None, ""]}},
    )
    return [str(uid) for uid in rows if isinstance(uid, str) and uid.strip()]


async def _admin_user_match(
    db: AsyncIOMotorDatabase,
    *,
    q: str | None,
    segment: str,
    provider: str,
) -> dict:
    match: dict = {}
    clauses: list[dict] = []
    needle = (q or "").strip()
    if needle:
        pattern = _escape_regex(needle)
        clauses.append(
            {
                "$or": [
                    {"email": {"$regex": pattern, "$options": "i"}},
                    {"name": {"$regex": pattern, "$options": "i"}},
                    {"phone": {"$regex": pattern, "$options": "i"}},
                ]
            }
        )
    if provider in ("email", "google"):
        match["auth_provider"] = provider
    if segment == "pets":
        match["firebase_uid"] = {"$in": await _pet_uids(db)}
    elif segment == "team":
        match["firebase_uid"] = {"$in": await _team_uids(db)}
    elif segment == "premium":
        match["subscription.plan"] = "premium"
    elif segment == "unverified":
        match["email_verified"] = False
        match["auth_provider"] = "email"
    elif segment == "admins":
        emails = sorted(settings.ragly_admin_emails)
        match["email"] = {"$in": emails}
    if clauses:
        if match:
            clauses.append(match)
            return {"$and": clauses}
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}
    return match


async def _decorate_admin_users(
    db: AsyncIOMotorDatabase,
    rows: list[dict],
) -> list[AdminUserOut]:
    uids = [str(row.get("firebase_uid") or "") for row in rows if row.get("firebase_uid")]
    uids = [uid for uid in uids if uid]
    pet_counts: dict[str, int] = {uid: 0 for uid in uids}
    if uids:
        pet_rows = await db.pets.aggregate(
            [
                {"$match": {"user_id": {"$in": uids}}},
                {"$group": {"_id": "$user_id", "n": {"$sum": 1}}},
            ]
        ).to_list(None)
        for row in pet_rows:
            key = str(row.get("_id") or "")
            if key:
                pet_counts[key] = int(row.get("n") or 0)

    memberships_by_uid: dict[str, list[AdminUserMembership]] = {uid: [] for uid in uids}
    if uids:
        member_rows = await db.business_members.find(
            {"user_id": {"$in": uids}},
            {"user_id": 1, "business_id": 1, "role": 1},
        ).to_list(None)
        business_ids: list[ObjectId] = []
        for row in member_rows:
            business_id = str(row.get("business_id") or "")
            if ObjectId.is_valid(business_id):
                business_ids.append(ObjectId(business_id))
        names: dict[str, str] = {}
        if business_ids:
            businesses = await db.businesses.find(
                {"_id": {"$in": business_ids}},
                {"name": 1},
            ).to_list(None)
            for business in businesses:
                names[str(business["_id"])] = str(business.get("name") or "").strip() or "—"
        for row in member_rows:
            uid = str(row.get("user_id") or "")
            business_id = str(row.get("business_id") or "")
            if not uid or not business_id:
                continue
            memberships_by_uid.setdefault(uid, []).append(
                AdminUserMembership(
                    business_id=business_id,
                    business_name=names.get(business_id, "—"),
                    role=str(row.get("role") or "member"),
                )
            )

    out: list[AdminUserOut] = []
    for row in rows:
        data = doc_to_dict(row)
        uid = str(row.get("firebase_uid") or "")
        email = str(data.get("email") or "").strip().lower()
        plan = normalize_subscription(row.get("subscription") if isinstance(row.get("subscription"), dict) else None).get(
            "plan",
            "free",
        )
        provider = data.get("auth_provider") or row.get("auth_provider") or "email"
        if provider not in ("email", "google"):
            provider = "email"
        created_at = data.get("created_at") or row.get("created_at") or datetime.now(timezone.utc)
        last_login = data.get("last_login_at") or row.get("last_login_at")
        out.append(
            AdminUserOut(
                id=str(data.get("id") or row.get("_id") or ""),
                email=email or "—",
                name=_account_name(row),
                phone=_optional_text(row, "phone"),
                photo_url=_optional_text(row, "photo_url"),
                auth_provider=provider,
                email_verified=bool(data.get("email_verified", False)),
                created_at=created_at,
                last_login_at=last_login,
                plan=plan if plan in ("free", "premium") else "free",
                is_ragly_admin=settings.is_ragly_admin(email),
                pet_count=pet_counts.get(uid, 0),
                memberships=memberships_by_uid.get(uid, []),
            )
        )
    return out


@admin_router.get("/admin/users/summary", response_model=AdminUserCounts)
async def admin_users_summary(
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """High-level account counts for the admin Users tab."""
    _require_admin(current_user)
    pet_uids = await _pet_uids(db)
    team_uids = await _team_uids(db)
    total = await db.users.count_documents({})
    with_pets = await db.users.count_documents({"firebase_uid": {"$in": pet_uids}}) if pet_uids else 0
    on_team = await db.users.count_documents({"firebase_uid": {"$in": team_uids}}) if team_uids else 0
    premium = await db.users.count_documents({"subscription.plan": "premium"})
    unverified = await db.users.count_documents({"auth_provider": "email", "email_verified": False})
    return AdminUserCounts(
        total=total,
        with_pets=with_pets,
        on_team=on_team,
        premium=premium,
        unverified=unverified,
    )


@admin_router.get("/admin/users/page", response_model=AdminUserPage)
async def admin_users_page(
    limit: int = Query(default=20, ge=1, le=50),
    skip: int = Query(default=0, ge=0),
    q: str | None = None,
    segment: Literal["all", "pets", "team", "premium", "unverified", "admins"] = "all",
    provider: Literal["all", "email", "google"] = "all",
    sort: Literal["recent", "created", "name"] = "recent",
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Paginated account directory. Account + role counts only — no medical data."""
    _require_admin(current_user)
    match = await _admin_user_match(db, q=q, segment=segment, provider=provider)
    if sort == "name":
        sort_spec = [("name", 1), ("email", 1), ("_id", 1)]
    elif sort == "created":
        sort_spec = [("created_at", -1), ("_id", -1)]
    else:
        sort_spec = [("last_login_at", -1), ("created_at", -1), ("_id", -1)]
    rows = await db.users.find(match).sort(sort_spec).skip(skip).limit(limit + 1).to_list(None)
    has_more = len(rows) > limit
    total = await db.users.count_documents(match)
    return AdminUserPage(
        items=await _decorate_admin_users(db, rows[:limit]),
        total=total,
        has_more=has_more,
    )
