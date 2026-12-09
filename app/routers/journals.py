"""
journals.py — Pet health journals and their nested notes.

Route structure:
  GET    /pets/{pet_id}/journals?status=active|resolved
  POST   /pets/{pet_id}/journals
  GET    /pets/{pet_id}/journals/{id}
  PATCH  /pets/{pet_id}/journals/{id}
  PATCH  /pets/{pet_id}/journals/{id}/status
  DELETE /pets/{pet_id}/journals/{id}

  POST   /pets/{pet_id}/journals/{id}/notes
  PUT    /pets/{pet_id}/journals/{id}/notes/{note_id}
  DELETE /pets/{pet_id}/journals/{id}/notes/{note_id}

Design notes:
  - Journal has status "active" | "resolved". active ↔ resolved allowed.
  - JournalNote can have optional photo_url and linked_reminder_id.
  - List endpoint enriches each journal with latest_note_preview and
    linked_reminder_time for the home screen / list cards.
  - All notes deleted when parent journal is deleted (cascade).
"""
import logging

from fastapi import APIRouter, Depends, Query
from typing import Optional
from app.core.errors import ErrorCode, raise_api_error
from motor.motor_asyncio import AsyncIOMotorDatabase
from bson import ObjectId
from datetime import datetime, timezone

from app.core.database import get_database
from app.core.utils import (
    doc_to_dict,
    validate_pet_ownership,
    validate_entity_ownership,
    is_valid_object_id,
)
from app.middleware.auth import get_current_user
from app.models.journal import (
    JournalCreate,
    JournalUpdate,
    JournalStatusUpdate,
    JournalOut,
    JournalDetailOut,
    JournalNoteCreate,
    JournalNoteUpdate,
    JournalNoteOut,
)

router = APIRouter(prefix="/pets/{pet_id}/journals", tags=["journals"])
logger = logging.getLogger("petto")


async def _cancel_reminder(reminder_id: Optional[str], db) -> bool:
    """Delete a single linked reminder so it stops firing push notifications."""
    if not reminder_id or not is_valid_object_id(reminder_id):
        return False
    result = await db.reminders.delete_one({"_id": ObjectId(reminder_id)})
    deleted = getattr(result, "deleted_count", 0) or 0
    if deleted:
        logger.info("cancelled reminder %s (linked journal note removed/resolved)", reminder_id)
    return bool(deleted)


async def _cancel_reminders_for_journal(journal_id: str, db) -> int:
    """
    Delete every reminder linked to any note under this journal.
    Used when a condition is resolved or deleted so the user stops
    receiving pushes for a health item they've closed out.
    """
    notes = await db.journal_notes.find(
        {"journal_id": journal_id, "linked_reminder_id": {"$ne": None}}
    ).to_list(None)
    cancelled = 0
    for note in notes:
        if await _cancel_reminder(note.get("linked_reminder_id"), db):
            cancelled += 1
    return cancelled


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _build_note_out(note_doc: dict, db) -> JournalNoteOut:
    """
    Convert a raw journal_notes document to JournalNoteOut.
    Populates linked_reminder_date and linked_reminder_time if linked.
    """
    d = doc_to_dict(note_doc)
    d.setdefault("photo_url", None)
    d.setdefault("linked_reminder_id", None)
    linked_id = d.get("linked_reminder_id")
    if linked_id and is_valid_object_id(linked_id):
        reminder = await db.reminders.find_one({"_id": ObjectId(linked_id)})
        if reminder:
            d["linked_reminder_date"] = reminder.get("date")
            d["linked_reminder_time"] = reminder.get("time")
    return JournalNoteOut(**d)


async def _get_journal_preview(
    journal_id: str, db
) -> tuple[
    Optional[str],
    Optional[str],
    Optional[str],
    Optional[str],
    Optional[str],
    Optional[datetime],
]:
    """
    For list cards return:
      latest_note_preview, latest_note_id, latest_note_photo_url,
      linked_reminder_date, linked_reminder_time (only if the latest note has one),
      latest_note_created_at.
    """
    latest = await db.journal_notes.find_one(
        {"journal_id": journal_id},
        sort=[("created_at", -1)],
    )
    if not latest:
        return None, None, None, None, None, None

    preview = (latest.get("text") or "")[:100]
    latest_note_id = str(latest["_id"])
    latest_note_photo_url = latest.get("photo_url")
    latest_created_at = latest.get("created_at")

    # Reminder on the card only when the *latest* note itself has a linked reminder.
    linked_date = None
    linked_time = None
    linked_id = latest.get("linked_reminder_id")
    if linked_id and is_valid_object_id(linked_id):
        reminder = await db.reminders.find_one({"_id": ObjectId(linked_id)})
        if reminder:
            linked_date = reminder.get("date")
            linked_time = reminder.get("time")

    return preview, latest_note_id, latest_note_photo_url, linked_date, linked_time, latest_created_at


def _journal_out_from_parts(
    doc: dict,
    *,
    preview: Optional[str],
    latest_note_id: Optional[str],
    latest_photo: Optional[str],
    linked_date: Optional[str],
    linked_time: Optional[str],
    latest_created_at: Optional[datetime],
) -> JournalOut:
    """Assemble JournalOut safely for legacy / reopened documents."""
    d = doc_to_dict(doc)
    d.setdefault("resolved_at", None)
    d.setdefault("description", None)
    d["latest_note_preview"] = preview
    d["latest_note_id"] = latest_note_id
    d["latest_note_photo_url"] = latest_photo
    d["linked_reminder_date"] = linked_date
    d["linked_reminder_time"] = linked_time
    d["updated_at"] = latest_created_at or d.get("resolved_at") or d.get("created_at")
    return JournalOut(**d)


async def _enrich_journal(doc: dict, db) -> JournalOut:
    """Build JournalOut with preview fields for list cards."""
    journal_id = str(doc.get("_id") or doc.get("id"))
    preview, latest_note_id, latest_photo, linked_date, linked_time, latest_created_at = (
        await _get_journal_preview(journal_id, db)
    )
    return _journal_out_from_parts(
        doc,
        preview=preview,
        latest_note_id=latest_note_id,
        latest_photo=latest_photo,
        linked_date=linked_date,
        linked_time=linked_time,
        latest_created_at=latest_created_at,
    )


async def _enrich_journals(docs: list[dict], db) -> list[JournalOut]:
    """
    Batch-enrich list cards: one notes aggregation + one reminders query
    instead of N+1 per journal (avoids home/journal timeouts).
    """
    if not docs:
        return []

    journal_ids = [str(d["_id"]) for d in docs]
    latest_by_journal: dict[str, dict] = {}
    pipeline = [
        {"$match": {"journal_id": {"$in": journal_ids}}},
        {"$sort": {"created_at": -1, "_id": -1}},
        {"$group": {"_id": "$journal_id", "latest": {"$first": "$$ROOT"}}},
    ]
    async for row in db.journal_notes.aggregate(pipeline):
        latest_by_journal[str(row["_id"])] = row["latest"]

    reminder_oids: list[ObjectId] = []
    for note in latest_by_journal.values():
        linked_id = note.get("linked_reminder_id")
        if linked_id and is_valid_object_id(linked_id):
            reminder_oids.append(ObjectId(linked_id))

    reminders_by_id: dict[str, dict] = {}
    if reminder_oids:
        async for rem in db.reminders.find({"_id": {"$in": reminder_oids}}):
            reminders_by_id[str(rem["_id"])] = rem

    out: list[JournalOut] = []
    for doc in docs:
        jid = str(doc["_id"])
        latest = latest_by_journal.get(jid)
        if not latest:
            out.append(
                _journal_out_from_parts(
                    doc,
                    preview=None,
                    latest_note_id=None,
                    latest_photo=None,
                    linked_date=None,
                    linked_time=None,
                    latest_created_at=None,
                )
            )
            continue

        linked_date = None
        linked_time = None
        linked_id = latest.get("linked_reminder_id")
        if linked_id and linked_id in reminders_by_id:
            rem = reminders_by_id[linked_id]
            linked_date = rem.get("date")
            linked_time = rem.get("time")

        out.append(
            _journal_out_from_parts(
                doc,
                preview=(latest.get("text") or "")[:100],
                latest_note_id=str(latest["_id"]),
                latest_photo=latest.get("photo_url"),
                linked_date=linked_date,
                linked_time=linked_time,
                latest_created_at=latest.get("created_at"),
            )
        )
    return out


# ---------------------------------------------------------------------------
# List journals
# ---------------------------------------------------------------------------

@router.get("", response_model=list[JournalOut])
async def list_journals(
    pet_id: str,
    status: str = Query("active", pattern="^(active|resolved)$"),
    limit: Optional[int] = Query(None, ge=1, le=50, description="Page size (omit for all)."),
    cursor: Optional[str] = Query(None, description="Pass the last item's id to get the next page."),
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Return journals filtered by status, newest first.

    Pagination (health main screen):
      - Pass `limit` (e.g. 5) to page. The response is an array; there are more
        pages when you receive exactly `limit` items — use the last item's `id`
        as `cursor` for the next request.
      - Omit `limit` to get everything (used by the home summary).
    """
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    query = {"pet_id": pet_id, "status": status}
    if cursor and is_valid_object_id(cursor):
        query["_id"] = {"$lt": ObjectId(cursor)}
    docs = await db.journals.find(query, sort=[("_id", -1)]).to_list(limit or None)
    if limit:
        docs = docs[:limit]
    return await _enrich_journals(docs, db)


# ---------------------------------------------------------------------------
# Create journal
# ---------------------------------------------------------------------------

@router.post("", response_model=JournalOut, status_code=201)
async def create_journal(
    pet_id: str,
    body: JournalCreate,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Create a new health journal entry."""
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    doc = {
        "pet_id": pet_id,
        "title": body.title,
        "description": (body.description or "").strip() or None,
        "status": "active",
        "created_at": datetime.now(timezone.utc),
        "resolved_at": None,
    }
    result = await db.journals.insert_one(doc)
    doc["_id"] = result.inserted_id
    return await _enrich_journal(doc, db)


# ---------------------------------------------------------------------------
# Get single journal (with all notes)
# ---------------------------------------------------------------------------

@router.get("/{journal_id}", response_model=JournalDetailOut)
async def get_journal(
    pet_id: str,
    journal_id: str,
    notes_limit: Optional[int] = Query(None, ge=1, le=50),
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Return a journal with its notes (newest first). Pass notes_limit to page."""
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    journal = await validate_entity_ownership("journals", journal_id, pet_id, db)

    note_docs = await db.journal_notes.find(
        {"journal_id": journal_id},
        sort=[("_id", -1)],
    ).to_list(notes_limit or None)
    if notes_limit:
        note_docs = note_docs[:notes_limit]

    notes = [await _build_note_out(n, db) for n in note_docs]
    preview, latest_note_id, latest_photo, linked_date, linked_time, latest_created_at = (
        await _get_journal_preview(journal_id, db)
    )
    base = _journal_out_from_parts(
        journal,
        preview=preview,
        latest_note_id=latest_note_id,
        latest_photo=latest_photo,
        linked_date=linked_date,
        linked_time=linked_time,
        latest_created_at=latest_created_at,
    )
    return JournalDetailOut(**base.model_dump(), notes=notes)


# ---------------------------------------------------------------------------
# List notes for a journal (paginated timeline)
# ---------------------------------------------------------------------------

@router.get("/{journal_id}/notes", response_model=list[JournalNoteOut])
async def list_journal_notes(
    pet_id: str,
    journal_id: str,
    limit: Optional[int] = Query(None, ge=1, le=50, description="Page size (e.g. 5)."),
    cursor: Optional[str] = Query(None, description="Pass the last note's id for the next (older) page."),
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Return a journal's notes newest-first, for the timeline screen.

    Pagination: pass `limit` (e.g. 5); there are older notes when you receive
    exactly `limit` items — use the last note's `id` as `cursor` to load older ones.
    Each note includes linked_reminder_date/time when a reminder is attached.
    """
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    await validate_entity_ownership("journals", journal_id, pet_id, db)

    query = {"journal_id": journal_id}
    if cursor and is_valid_object_id(cursor):
        query["_id"] = {"$lt": ObjectId(cursor)}
    docs = await db.journal_notes.find(query, sort=[("_id", -1)]).to_list(limit or None)
    if limit:
        docs = docs[:limit]
    return [await _build_note_out(n, db) for n in docs]


# ---------------------------------------------------------------------------
# Update journal (title / description)
# ---------------------------------------------------------------------------

@router.patch("/{journal_id}", response_model=JournalOut)
async def update_journal(
    pet_id: str,
    journal_id: str,
    body: JournalUpdate,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Update a journal's title and/or description."""
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    await validate_entity_ownership("journals", journal_id, pet_id, db)

    updates = body.model_dump(exclude_unset=True)
    if "title" in updates:
        title = (updates["title"] or "").strip()
        if not title:
            raise_api_error(422, ErrorCode.NO_FIELDS_TO_UPDATE)
        updates["title"] = title
    if "description" in updates:
        updates["description"] = (updates["description"] or "").strip() or None

    if not updates:
        raise_api_error(422, ErrorCode.NO_FIELDS_TO_UPDATE)

    await db.journals.update_one(
        {"_id": ObjectId(journal_id)},
        {"$set": updates},
    )
    updated = await db.journals.find_one({"_id": ObjectId(journal_id)})
    return await _enrich_journal(updated, db)


# ---------------------------------------------------------------------------
# Update journal status (active → resolved)
# ---------------------------------------------------------------------------

@router.patch("/{journal_id}/status", response_model=JournalOut)
async def update_journal_status(
    pet_id: str,
    journal_id: str,
    body: JournalStatusUpdate,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Update a journal status: active → resolved, or resolved → active (reopen).
    """
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    journal = await validate_entity_ownership("journals", journal_id, pet_id, db)

    current = journal.get("status")
    target = body.status

    if current == target:
        if target == "resolved":
            raise_api_error(422, ErrorCode.ALREADY_RESOLVED)
        raise_api_error(422, ErrorCode.FAILED_TO_SAVE)

    if target == "resolved":
        now = datetime.now(timezone.utc)
        await db.journals.update_one(
            {"_id": ObjectId(journal_id)},
            {"$set": {"status": "resolved", "resolved_at": now}},
        )
        await _cancel_reminders_for_journal(journal_id, db)
    else:
        await db.journals.update_one(
            {"_id": ObjectId(journal_id)},
            {"$set": {"status": "active", "resolved_at": None}},
        )

    updated = await db.journals.find_one({"_id": ObjectId(journal_id)})
    return await _enrich_journal(updated, db)


# ---------------------------------------------------------------------------
# Delete journal (cascade notes)
# ---------------------------------------------------------------------------

@router.delete("/{journal_id}", status_code=204)
async def delete_journal(
    pet_id: str,
    journal_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Delete a journal and all its notes (and their linked reminders)."""
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    await validate_entity_ownership("journals", journal_id, pet_id, db)
    # Cancel reminders first (needs the notes to still exist to read their links).
    await _cancel_reminders_for_journal(journal_id, db)
    await db.journal_notes.delete_many({"journal_id": journal_id})
    await db.journals.delete_one({"_id": ObjectId(journal_id)})


# ===========================================================================
# JournalNote sub-routes
# ===========================================================================

@router.post("/{journal_id}/notes", response_model=JournalNoteOut, status_code=201)
async def add_note(
    pet_id: str,
    journal_id: str,
    body: JournalNoteCreate,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Add a note to a journal.
    If linked_reminder_id is provided, validate it belongs to the same pet.
    """
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    await validate_entity_ownership("journals", journal_id, pet_id, db)

    # Validate linked reminder belongs to same pet
    if body.linked_reminder_id:
        await validate_entity_ownership(
            "reminders", body.linked_reminder_id, pet_id, db
        )

    doc = {
        "journal_id": journal_id,
        "text": body.text,
        "photo_url": body.photo_url,
        "linked_reminder_id": body.linked_reminder_id,
        "created_at": datetime.now(timezone.utc),
    }
    result = await db.journal_notes.insert_one(doc)
    doc["_id"] = result.inserted_id
    return await _build_note_out(doc, db)


@router.put("/{journal_id}/notes/{note_id}", response_model=JournalNoteOut)
async def update_note(
    pet_id: str,
    journal_id: str,
    note_id: str,
    body: JournalNoteUpdate,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """
    Update a journal note.
    Pass `photo_url: null` to remove the photo.
    Pass `linked_reminder_id: null` to unlink the reminder.
    Only explicitly provided fields are updated.
    """
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    await validate_entity_ownership("journals", journal_id, pet_id, db)
    await validate_entity_ownership(
        "journal_notes", note_id, journal_id, db, parent_field="journal_id"
    )

    updates = body.model_dump(exclude_unset=True)

    # Validate new linked_reminder_id if being set (not null)
    new_linked = updates.get("linked_reminder_id")
    if new_linked is not None:
        await validate_entity_ownership("reminders", new_linked, pet_id, db)

    if not updates:
        raise_api_error(422, ErrorCode.NO_FIELDS_TO_UPDATE)

    await db.journal_notes.update_one(
        {"_id": ObjectId(note_id)}, {"$set": updates}
    )
    updated = await db.journal_notes.find_one({"_id": ObjectId(note_id)})
    return await _build_note_out(updated, db)


@router.delete("/{journal_id}/notes/{note_id}", status_code=204)
async def delete_note(
    pet_id: str,
    journal_id: str,
    note_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Delete a single journal note and cancel its linked reminder (stop stale pushes)."""
    await validate_pet_ownership(pet_id, current_user["uid"], db)
    await validate_entity_ownership("journals", journal_id, pet_id, db)
    note = await validate_entity_ownership(
        "journal_notes", note_id, journal_id, db, parent_field="journal_id"
    )
    await _cancel_reminder(note.get("linked_reminder_id"), db)
    await db.journal_notes.delete_one({"_id": ObjectId(note_id)})