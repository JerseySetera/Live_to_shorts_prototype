"""SQLAlchemy models + project status rules for the local prototype."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# ----------------------------------------------------------------- enums -----


def utcnow() -> datetime:
    return datetime.utcnow()


class ProjectStatus:
    DRAFT = "DRAFT"
    WAITING_UPLOAD = "WAITING_UPLOAD"
    UPLOADED = "UPLOADED"
    PROCESSING = "PROCESSING"
    NEEDS_CLIP_SELECTION = "NEEDS_CLIP_SELECTION"
    RENDERING = "RENDERING"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    READY_TO_DELIVER = "READY_TO_DELIVER"
    DELIVERED = "DELIVERED"
    REVISION_REQUESTED = "REVISION_REQUESTED"
    FAILED = "FAILED"
    ARCHIVED = "ARCHIVED"


PROJECT_STATUSES = [
    ProjectStatus.DRAFT,
    ProjectStatus.WAITING_UPLOAD,
    ProjectStatus.UPLOADED,
    ProjectStatus.PROCESSING,
    ProjectStatus.NEEDS_CLIP_SELECTION,
    ProjectStatus.RENDERING,
    ProjectStatus.NEEDS_REVIEW,
    ProjectStatus.READY_TO_DELIVER,
    ProjectStatus.DELIVERED,
    ProjectStatus.REVISION_REQUESTED,
    ProjectStatus.FAILED,
    ProjectStatus.ARCHIVED,
]

P = ProjectStatus

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    P.DRAFT: {P.WAITING_UPLOAD, P.ARCHIVED},
    P.WAITING_UPLOAD: {P.UPLOADED, P.DRAFT, P.FAILED, P.ARCHIVED},
    P.UPLOADED: {P.PROCESSING, P.NEEDS_CLIP_SELECTION, P.WAITING_UPLOAD, P.FAILED, P.ARCHIVED},
    P.PROCESSING: {P.NEEDS_CLIP_SELECTION, P.UPLOADED, P.FAILED, P.ARCHIVED},
    P.NEEDS_CLIP_SELECTION: {P.RENDERING, P.PROCESSING, P.UPLOADED, P.FAILED, P.ARCHIVED},
    P.RENDERING: {P.NEEDS_REVIEW, P.NEEDS_CLIP_SELECTION, P.FAILED, P.ARCHIVED},
    P.NEEDS_REVIEW: {P.READY_TO_DELIVER, P.RENDERING, P.REVISION_REQUESTED, P.FAILED, P.ARCHIVED},
    P.READY_TO_DELIVER: {P.DELIVERED, P.NEEDS_REVIEW, P.ARCHIVED},
    P.DELIVERED: {P.REVISION_REQUESTED, P.ARCHIVED, P.READY_TO_DELIVER},
    P.REVISION_REQUESTED: {P.NEEDS_CLIP_SELECTION, P.PROCESSING, P.RENDERING, P.NEEDS_REVIEW, P.FAILED, P.ARCHIVED},
    P.FAILED: {P.DRAFT, P.UPLOADED, P.PROCESSING, P.WAITING_UPLOAD, P.ARCHIVED},
    P.ARCHIVED: {P.DRAFT},
}


def can_transition(current: str | None, target: str | None) -> bool:
    """Status rules. Same-status 'transitions' are always allowed (no-op saves)."""
    if not current or not target:
        return False
    if current == target:
        return True
    if target not in PROJECT_STATUSES:
        return False
    return target in ALLOWED_TRANSITIONS.get(current, set())


class ClipStatus:
    CANDIDATE = "CANDIDATE"      # suggested / manually added, not chosen yet
    SELECTED = "SELECTED"        # chosen as one of the 10 deliverables
    RENDERED = "RENDERED"        # MP4 draft produced, waiting for a human
    APPROVED = "APPROVED"        # human approved -> included in the delivery ZIP
    REJECTED = "REJECTED"        # human rejected -> never packaged
    FAILED = "FAILED"            # last render attempt failed


CLIP_STATUSES = [
    ClipStatus.CANDIDATE,
    ClipStatus.SELECTED,
    ClipStatus.RENDERED,
    ClipStatus.APPROVED,
    ClipStatus.REJECTED,
    ClipStatus.FAILED,
]


class JobStatus:
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class JobType:
    TRANSCRIBE = "transcribe"
    HIGHLIGHTS = "highlights"
    ANALYZE = "analyze"
    RENDER_CLIP = "render_clip"
    PACKAGE = "package"


# --------------------------------------------------------------- clients -----


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    contact: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    # --- brand kit (a client is the seller's shop / brand) ------------------
    handle: Mapped[str] = mapped_column(String(80), default="", nullable=False)  # @shop
    logo_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    accent_color: Mapped[str] = mapped_column(String(9), default="", nullable=False)  # #RRGGBB
    caption_preset: Mapped[str] = mapped_column(String(30), default="", nullable=False)
    live_schedule: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    teaser_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    teaser_text: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    # "Locos=Lacoste, Baileese=Bailey's": words speech-to-text keeps mishearing.
    word_fixes: Mapped[str] = mapped_column(Text, default="", nullable=False)

    # Projects survive a client delete: the FK is ON DELETE SET NULL, so the
    # ORM must not cascade-delete them (only DB-level NULL-ing applies).
    projects: Mapped[list["Project"]] = relationship(
        "Project", back_populates="client", passive_deletes=True
    )

    @property
    def logo_url(self) -> str:
        if not self.logo_path:
            return ""
        return f"/media/brands/{Path(self.logo_path).name}"

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Client {self.id} {self.name!r}>"


# -------------------------------------------------------------- projects -----


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True
    )
    project_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    product_category: Mapped[str] = mapped_column(String(120), default="Other", nullable=False)
    product_details: Mapped[str] = mapped_column(Text, default="", nullable=False)
    language: Mapped[str] = mapped_column(String(40), default="English", nullable=False)
    platform: Mapped[str] = mapped_column(String(60), default="TikTok Live", nullable=False)
    package_price: Mapped[float] = mapped_column(Float, default=1888.0, nullable=False)
    status: Mapped[str] = mapped_column(String(40), default=ProjectStatus.DRAFT, nullable=False, index=True)
    source_permission: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    music_rights_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source_video_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_duration: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # --- live-selling analysis ---------------------------------------------
    # layout_default: crop | blur_pad | split | vertical
    layout_default: Mapped[str] = mapped_column(String(20), default="crop", nullable=False)
    target_clip_count: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    chat_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    chat_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    analysis_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    analysis_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    analysis_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Mine Board: {claim_key: {"status": ..., "buyer": ...}} the seller set by hand
    orders_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False, deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    client: Mapped[Client | None] = relationship("Client", back_populates="projects")
    transcripts: Mapped[list["Transcript"]] = relationship(
        "Transcript", back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    products: Mapped[list["Product"]] = relationship(
        "Product", back_populates="project", cascade="all, delete-orphan", passive_deletes=True,
        order_by="Product.sort_order",
    )
    clips: Mapped[list["Clip"]] = relationship(
        "Clip", back_populates="project", cascade="all, delete-orphan", passive_deletes=True,
        order_by="Clip.sort_order",
    )
    jobs: Mapped[list["ProcessingJob"]] = relationship(
        "ProcessingJob", back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    expenses: Mapped[list["Expense"]] = relationship(
        "Expense", back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    deliveries: Mapped[list["Delivery"]] = relationship(
        "Delivery", back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (Index("ix_projects_status_created", "status", "created_at"),)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Project {self.id} {self.project_name!r} {self.status}>"

    @property
    def transcript(self) -> "Transcript | None":
        return self.transcripts[0] if self.transcripts else None


# ----------------------------------------------------------- transcripts -----


class Transcript(Base):
    __tablename__ = "transcripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Deferred: a four-hour transcript is several MB of JSON. Status checks
    # and list pages only need to know a transcript exists, so the big
    # columns load on first access instead of on every status poll.
    transcript_text: Mapped[str] = mapped_column(Text, default="", nullable=False, deferred=True)
    segments_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False, deferred=True)
    srt_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # origin: "whisper" | "manual" | "srt" | "demo"  (kept honest in the UI)
    origin: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    project: Mapped[Project] = relationship("Project", back_populates="transcripts")


# --------------------------------------------------------------- products ----


class Product(Base):
    """One item shown during the livestream.

    The catalog gives the clipper something the transcript alone cannot:
    which product a moment is about, its real price, and (optionally) a product
    photo for the split layout. Aliases catch the seller's short names.
    """

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    aliases: Mapped[str] = mapped_column(Text, default="", nullable=False)
    price_text: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    image_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # Optional appearance window inside the recording (seconds). When set, the
    # matcher also uses time, which helps when the seller never names the item.
    start_time: Mapped[float | None] = mapped_column(Float, nullable=True)
    end_time: Mapped[float | None] = mapped_column(Float, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    project: Mapped[Project] = relationship("Project", back_populates="products")

    @property
    def alias_list(self) -> list[str]:
        return [part.strip() for part in str(self.aliases or "").split(",") if part.strip()]

    @property
    def image_url(self) -> str:
        """Local /media URL for the uploaded product photo, or ''."""
        if not self.image_path:
            return ""
        name = Path(self.image_path).name
        return f"/media/products/project_{self.project_id}/{name}"

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Product {self.id} {self.name!r}>"


# ------------------------------------------------------------------ clips ----


class Clip(Base):
    __tablename__ = "clips"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    start_time: Mapped[float] = mapped_column(Float, nullable=False)
    end_time: Mapped[float] = mapped_column(Float, nullable=False)
    category: Mapped[str] = mapped_column(String(80), default="Product demonstration", nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    hook: Mapped[str] = mapped_column(Text, default="", nullable=False)
    caption: Mapped[str] = mapped_column(Text, default="", nullable=False)
    cta: Mapped[str] = mapped_column(Text, default="", nullable=False)
    hashtags: Mapped[str] = mapped_column(Text, default="", nullable=False)
    transcript_evidence: Mapped[str] = mapped_column(Text, default="", nullable=False)
    explanation: Mapped[str] = mapped_column(Text, default="", nullable=False)
    crop_position: Mapped[str] = mapped_column(String(20), default="center", nullable=False)
    layout: Mapped[str] = mapped_column(String(20), default="crop", nullable=False)
    subtitle_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Per-clip render options: cut pauses (False = keep this clip's timing
    # as-is, e.g. a silent product reveal) and the caption design ("" = the
    # preset chosen in Settings).
    remove_pauses: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    caption_preset: Mapped[str] = mapped_column(String(30), default="", nullable=False)
    # Length of the rendered MP4 (shorter than end-start when pauses were cut).
    rendered_duration: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # True after the transcript was fixed under this clip: re-render to update its captions
    captions_stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The price burned into the current render, to catch stale stickers.
    rendered_price: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default=ClipStatus.CANDIDATE, nullable=False, index=True)
    output_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # --- live-selling scoring and metadata ----------------------------------
    score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False, index=True)
    score_breakdown_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    signal_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    product_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True
    )
    product_name: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    price_text: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    offer_text: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    badge_text: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    chat_evidence: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # origin: "analysis" | "ollama" | "manual" | "demo"
    origin: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    project: Mapped[Project] = relationship("Project", back_populates="clips")
    results: Mapped[list["ClipResult"]] = relationship(
        "ClipResult", back_populates="clip", cascade="all, delete-orphan", passive_deletes=True
    )
    product: Mapped[Product | None] = relationship("Product")

    __table_args__ = (
        Index("ix_clips_project_status", "project_id", "status"),
        Index("ix_clips_project_order", "project_id", "sort_order"),
    )

    @property
    def duration(self) -> float:
        return max(0.0, round(self.end_time - self.start_time, 3))

    @property
    def score_breakdown(self) -> dict:
        try:
            data = json.loads(self.score_breakdown_json or "{}")
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}


# -------------------------------------------------------- processing jobs ---


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    clip_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("clips.id", ondelete="CASCADE"), nullable=True, index=True
    )
    job_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default=JobStatus.PENDING, nullable=False, index=True)
    progress: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Last time the running job reported progress (stall detection).
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    project: Mapped[Project] = relationship("Project", back_populates="jobs")
    clip: Mapped[Clip | None] = relationship("Clip")

    __table_args__ = (
        Index("ix_jobs_status_created", "status", "created_at"),
        Index("ix_jobs_project_type_status", "project_id", "job_type", "status"),
    )

    @property
    def runtime_seconds(self) -> float:
        if self.started_at and self.completed_at:
            return max(0.0, (self.completed_at - self.started_at).total_seconds())
        return 0.0


# --------------------------------------------------------------- expenses ----


class Expense(Base):
    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    category: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    project: Mapped[Project | None] = relationship("Project", back_populates="expenses")

    __table_args__ = (Index("ix_expenses_category_created", "category", "created_at"),)


# ----------------------------------------------------------- clip results ---


class ClipResult(Base):
    """What a posted clip did on one platform, typed in by the seller."""

    __tablename__ = "clip_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    clip_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("clips.id", ondelete="CASCADE"), nullable=False, index=True
    )
    platform: Mapped[str] = mapped_column(String(20), nullable=False)
    posted_on: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    views: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    orders: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sales: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    clip: Mapped[Clip] = relationship("Clip", back_populates="results")

    __table_args__ = (Index("ix_clip_results_clip_platform", "clip_id", "platform", unique=True),)


# -------------------------------------------------------------- deliveries ---


class Delivery(Base):
    __tablename__ = "deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    zip_path: Mapped[str] = mapped_column(Text, nullable=False)
    zip_size: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    clip_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    project: Mapped[Project] = relationship("Project", back_populates="deliveries")
