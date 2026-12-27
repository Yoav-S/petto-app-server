"""
errors.py — Stable API error codes for client-side i18n.

Responses use: {"detail": {"code": "<error_code>"}}
The client maps codes to localized strings (en/he).
"""
from enum import StrEnum

from fastapi import HTTPException


class ErrorCode(StrEnum):
    GENERIC = "generic"
    CHECK_CONNECTION = "check_connection"
    FAILED_TO_SAVE = "failed_to_save"
    NOT_FOUND = "not_found"
    UNAUTHORIZED = "unauthorized"
    INVALID_TOKEN = "invalid_token"
    OTP_INVALID = "otp_invalid"
    OTP_EXPIRED = "otp_expired"
    OTP_TOO_MANY_ATTEMPTS = "otp_too_many_attempts"
    OTP_RESEND_COOLDOWN = "otp_resend_cooldown"
    EMAIL_NOT_VERIFIED = "email_not_verified"
    EMAIL_SEND_FAILED = "email_send_failed"
    INVALID_EMAIL = "invalid_email"
    CONTACT_TOO_SOON = "contact_too_soon"
    CONTACT_INVALID = "contact_invalid"
    EMAIL_IN_USE = "email_in_use"
    NO_FIELDS_TO_UPDATE = "no_fields_to_update"
    ALREADY_RESOLVED = "already_resolved"
    DUPLICATE_REMINDER_DATETIME = "duplicate_reminder_datetime"
    REMINDER_DATETIME_IN_PAST = "reminder_datetime_in_past"
    CANNOT_DELETE_LAST_PET = "cannot_delete_last_pet"
    PREMIUM_REQUIRED_PET = "premium_required_pet"
    PREMIUM_REQUIRED_REMINDER = "premium_required_reminder"
    PREMIUM_REQUIRED_PET_ACCESS = "premium_required_pet_access"
    END_DATE_BEFORE_START = "end_date_before_start"
    ALERT_NOT_POSSIBLE = "alert_not_possible"
    VACCINATION_DATE_IN_FUTURE = "vaccination_date_in_future"
    VACCINATION_VALID_UNTIL_BEFORE_DATE = "vaccination_valid_until_before_date"
    BUSINESS_INCOMPLETE = "business_incomplete"
    BUSINESS_NOT_PENDING = "business_not_pending"
    BUSINESS_NAME_TAKEN = "business_name_taken"
    BUSINESS_EXISTS = "business_exists"
    BRANCH_INCOMPLETE = "branch_incomplete"
    BRANCH_NOT_PENDING = "branch_not_pending"
    BRANCH_NOT_EDITABLE = "branch_not_editable"
    BRANCH_HOURS_INVALID = "branch_hours_invalid"
    GEO_UNAVAILABLE = "geo_unavailable"
    SERVICE_AREA_ONE_LOCATION = "service_area_one_location"
    LOST_FOUND_INVALID = "lost_found_invalid"
    LOST_FOUND_PHOTO_INVALID = "lost_found_photo_invalid"


def raise_api_error_with(
    status_code: int,
    code: ErrorCode,
    extra: dict,
) -> None:
    """Like raise_api_error, with more keys next to `code` (for example missing fields)."""
    raise HTTPException(status_code=status_code, detail={"code": code.value, **extra})


def raise_api_error(
    status_code: int,
    code: ErrorCode,
    *,
    headers: dict[str, str] | None = None,
) -> None:
    raise HTTPException(
        status_code=status_code,
        detail={"code": code.value},
        headers=headers,
    )
