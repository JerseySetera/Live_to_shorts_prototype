"""Pydantic schemas used by the JSON endpoints (forms use plain HTML)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.models import PROJECT_STATUSES, ClipStatus, ProjectStatus


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    contact: str = ""


class ClientOut(ClientIn):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


class ProjectIn(BaseModel):
    project_name: str = Field(min_length=1, max_length=255)
    client_id: int | None = None
    product_category: str = "Other"
    product_details: str = ""
    language: str = "English"
    package_price: float = Field(default=1888.0, ge=0)
    deadline: str | None = None
    source_permission: bool = False
    music_rights_confirmed: bool = False


class ProjectPatch(BaseModel):
    """Partial update; any omitted field keeps its current value."""

    project_name: str | None = Field(default=None, min_length=1, max_length=255)
    client_id: int | None = None
    product_category: str | None = None
    product_details: str | None = None
    language: str | None = None
    package_price: float | None = Field(default=None, ge=0)
    deadline: str | None = None
    source_permission: bool | None = None
    music_rights_confirmed: bool | None = None

    @field_validator("language")
    @classmethod
    def _lang(cls, v: str | None) -> str | None:
        if v is not None and v not in ("English", "Tagalog", "Taglish", "Other"):
            raise ValueError("language must be English, Tagalog, Taglish or Other")
        return v


class StatusChange(BaseModel):
    status: str

    @field_validator("status")
    @classmethod
    def _status(cls, v: str) -> str:
        if v not in PROJECT_STATUSES:
            raise ValueError(f"unknown status {v!r}")
        return v


class ClipIn(BaseModel):
    start_time: float = Field(ge=0)
    end_time: float = Field(gt=0)
    category: str = "Product benefit"
    title: str = ""
    hook: str = ""
    caption: str = ""
    cta: str = ""
    explanation: str = ""
    transcript_evidence: str = ""


class ClipPatch(BaseModel):
    start_time: float | None = Field(default=None, ge=0)
    end_time: float | None = Field(default=None, gt=0)
    category: str | None = None
    title: str | None = None
    hook: str | None = None
    caption: str | None = None
    cta: str | None = None
    explanation: str | None = None
    transcript_evidence: str | None = None
    crop_position: str | None = None
    subtitle_enabled: bool | None = None

    @field_validator("crop_position")
    @classmethod
    def _crop(cls, v: str | None) -> str | None:
        if v is not None and v not in ("left", "center", "right"):
            raise ValueError("crop_position must be left, center or right")
        return v


class ClipAction(BaseModel):
    action: str  # select | deselect | approve | reject

    @field_validator("action")
    @classmethod
    def _action(cls, v: str) -> str:
        if v not in ("select", "deselect", "approve", "reject"):
            raise ValueError("action must be select, deselect, approve or reject")
        return v


class ClipOut(BaseModel):
    id: int
    project_id: int
    start_time: float
    end_time: float
    category: str
    title: str
    hook: str
    caption: str
    cta: str
    status: str

    model_config = {"from_attributes": True}


class JobOut(BaseModel):
    id: int
    project_id: int
    clip_id: int | None
    job_type: str
    status: str
    progress: float
    attempts: int
    error_message: str
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None

    model_config = {"from_attributes": True}


class ExpenseIn(BaseModel):
    category: str = Field(min_length=1, max_length=60)
    description: str = ""
    amount: float = Field(gt=0)
    project_id: int | None = None


class TranscriptIn(BaseModel):
    text: str = Field(min_length=1)
    segments: list[dict] | None = None


class StatusResult(BaseModel):
    status: str
    allowed: list[str]

    model_config = {"from_attributes": True}


def allowed_next_statuses(current: str) -> list[str]:
    from app.models import ALLOWED_TRANSITIONS

    return sorted(ALLOWED_TRANSITIONS.get(current, set()))


__all__ = [
    "ClientIn",
    "ClientOut",
    "ProjectIn",
    "ProjectPatch",
    "StatusChange",
    "ClipIn",
    "ClipPatch",
    "ClipAction",
    "ClipOut",
    "JobOut",
    "ExpenseIn",
    "TranscriptIn",
    "StatusResult",
    "allowed_next_statuses",
    "ClipStatus",
    "ProjectStatus",
]
