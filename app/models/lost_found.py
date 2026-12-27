"""Lost & Found reports published by pet owners."""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.contact import clean_phone

LostFoundKind = Literal["lost", "found"]
LostFoundStatus = Literal["open", "resolved", "hidden"]
PetType = Literal["dog", "cat"]
CollarState = Literal["yes", "no", "unknown"]


class LostFoundWrite(BaseModel):
    kind: LostFoundKind
    pet_type: PetType
    photos: list[str] = Field(default_factory=list)
    pet_name: str = Field(default="", max_length=80)
    title: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=1000)
    place_label: str = Field(default="", max_length=240)
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    seen_at: Optional[datetime] = None
    collar: Optional[CollarState] = None
    contact_name: str = Field(default="", max_length=80)
    contact_phone: str = Field(default="", max_length=32)

    @field_validator("photos")
    @classmethod
    def photos_clean(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            url = item.strip() if isinstance(item, str) else ""
            if url.startswith("https://") and url not in cleaned:
                cleaned.append(url[:2000])
        return cleaned[:5]

    @field_validator("pet_name", "title", "description", "place_label", "contact_name")
    @classmethod
    def text_clean(cls, value: str) -> str:
        return value.strip()

    @field_validator("contact_phone")
    @classmethod
    def phone_clean(cls, value: str) -> str:
        text = value.strip()
        if not text:
            return ""
        cleaned = clean_phone(text)
        if not cleaned:
            raise ValueError("invalid phone")
        return cleaned


class LostFoundStatusWrite(BaseModel):
    status: Literal["open", "resolved"]


class LostFoundOut(BaseModel):
    id: str
    kind: LostFoundKind
    pet_type: PetType
    photos: list[str] = Field(default_factory=list)
    pet_name: str = ""
    title: str = ""
    description: str = ""
    place_label: str = ""
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    seen_at: Optional[datetime] = None
    collar: Optional[CollarState] = None
    contact_name: str = ""
    contact_phone: str = ""
    status: LostFoundStatus
    created_at: datetime
    is_mine: bool = False
    distance_km: Optional[float] = None


class LostFoundPage(BaseModel):
    items: list[LostFoundOut]
    has_more: bool = False
    total: int = 0
