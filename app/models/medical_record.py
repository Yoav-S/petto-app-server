"""
medical_record.py — Pydantic models for MedicalRecord and HealthNote.

Architecture (from screen analysis):
  MedicalRecord = a health condition (e.g. "Allergy", "Ear infection")
    └── HealthNote  = a time-stamped observation within that condition

HealthNote can optionally carry:
  - photo_url       : Firebase Storage URL (client uploads, server stores URL)
  - linked_reminder_id : reference to an existing Reminder

MedicalRecord.status flows in one direction only: active → resolved.
"""
from pydantic import BaseModel, Field, model_validator
from typing import Optional
from datetime import datetime


# ---------------------------------------------------------------------------
# HealthNote
# ---------------------------------------------------------------------------

class HealthNoteCreate(BaseModel):
    """At least one of text, photo_url, or linked_reminder_id must be present."""
    text: str = Field("", max_length=300)
    photo_url: Optional[str] = None
    linked_reminder_id: Optional[str] = None     # must belong to same pet

    @model_validator(mode="after")
    def require_content(self):
        self.text = (self.text or "").strip()
        if not self.text and not self.photo_url and not self.linked_reminder_id:
            raise ValueError("note needs text, photo, or reminder")
        return self


class HealthNoteUpdate(BaseModel):
    """
    All fields optional. Pass `null` / None explicitly to clear photo or reminder.
    e.g. {"photo_url": null} removes the photo.
    """
    text: Optional[str] = Field(None, max_length=300)
    photo_url: Optional[str] = None
    linked_reminder_id: Optional[str] = None


class HealthNoteOut(BaseModel):
    id: str
    medical_record_id: str
    text: str
    photo_url: Optional[str] = None
    linked_reminder_id: Optional[str] = None
    # Flattened reminder display fields (populated when linked_reminder_id is set)
    linked_reminder_date: Optional[str] = None   # "YYYY-MM-DD"
    linked_reminder_time: Optional[str] = None   # "HH:MM"
    created_at: datetime


# ---------------------------------------------------------------------------
# MedicalRecord
# ---------------------------------------------------------------------------

class MedicalRecordCreate(BaseModel):
    title: str = Field(..., max_length=300)      # free-text condition name
    description: Optional[str] = Field(None, max_length=300)


class MedicalRecordStatusUpdate(BaseModel):
    """Used by PATCH .../status — active ↔ resolved."""
    status: str = Field(..., pattern="^(active|resolved)$")


class MedicalRecordUpdate(BaseModel):
    """Used by PATCH .../{id} — title and/or description."""
    title: Optional[str] = Field(None, max_length=300)
    description: Optional[str] = Field(None, max_length=300)


class MedicalRecordOut(BaseModel):
    id: str
    pet_id: str
    title: str
    description: Optional[str] = None
    status: str                                  # "active" | "resolved"
    created_at: datetime
    # Default None so reopen / legacy docs missing the key still serialize.
    resolved_at: Optional[datetime] = None
    # Preview fields for list cards (populated server-side)
    latest_note_preview: Optional[str] = None   # first 100 chars of latest note
    latest_note_id: Optional[str] = None        # id of the newest note (for edit deep-links)
    latest_note_photo_url: Optional[str] = None # photo on the newest note, if any
    linked_reminder_date: Optional[str] = None  # only when the newest note has a reminder
    linked_reminder_time: Optional[str] = None  # "HH:MM" from most recent note w/ reminder
    updated_at: Optional[datetime] = None        # latest note time (for "Updated …" label)


class MedicalRecordDetailOut(MedicalRecordOut):
    """Full detail view includes all notes, newest first."""
    notes: list[HealthNoteOut] = []
