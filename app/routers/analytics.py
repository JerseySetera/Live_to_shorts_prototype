"""Basic analytics built strictly from recorded figures (no invented numbers)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import redirect_with, render
from app.models import Clip, ClipStatus, Expense, JobStatus, ProcessingJob, Project, ProjectStatus

from app.services import results_service

router = APIRouter()

EXPENSE_CATEGORIES = [
    "AI tokens / API costs",
    "Labour",
    "Internet / data",
    "Processing / compute",
    "Other",
]


def compute_metrics(db: Session) -> dict:
    total_projects = db.query(func.count(Project.id)).scalar() or 0
    completed_projects = (
        db.query(func.count(Project.id)).filter(Project.status == ProjectStatus.DELIVERED).scalar() or 0
    )

    total_clips = db.query(func.count(Clip.id)).scalar() or 0
    approved_clips = db.query(func.count(Clip.id)).filter(Clip.status == ClipStatus.APPROVED).scalar() or 0
    generated_clips = (
        db.query(func.count(Clip.id))
        .filter(Clip.status.in_([ClipStatus.RENDERED, ClipStatus.APPROVED]))
        .scalar()
        or 0
    )

    # Revenue only counts orders that were actually delivered.
    revenue = (
        db.query(func.coalesce(func.sum(Project.package_price), 0.0))
        .filter(Project.status == ProjectStatus.DELIVERED)
        .scalar()
        or 0.0
    )
    pipeline = db.query(func.coalesce(func.sum(Project.package_price), 0.0)).scalar() or 0.0

    total_expenses = db.query(func.coalesce(func.sum(Expense.amount), 0.0)).scalar() or 0.0
    expense_rows = (
        db.query(Expense.category, func.coalesce(func.sum(Expense.amount), 0.0), func.count(Expense.id))
        .group_by(Expense.category)
        .order_by(func.sum(Expense.amount).desc())
        .all()
    )
    recent_expenses = db.query(Expense).order_by(Expense.created_at.desc()).limit(20).all()

    # Production time = actual time spent inside job runs (seconds).
    processing_seconds = (
        db.query(
            func.coalesce(
                func.sum(
                    func.julianday(ProcessingJob.completed_at) - func.julianday(ProcessingJob.started_at)
                ),
                0.0,
            )
        )
        .filter(
            ProcessingJob.status == JobStatus.COMPLETED,
            ProcessingJob.started_at.isnot(None),
            ProcessingJob.completed_at.isnot(None),
        )
        .scalar()
        or 0.0
    )
    processing_seconds *= 86400.0  # julianday differences are in days

    job_count = (
        db.query(func.count(ProcessingJob.id)).filter(ProcessingJob.status == JobStatus.COMPLETED).scalar() or 0
    )

    # Delivery lead time measured from creation to delivery, in days.
    delivered = (
        db.query(Project).filter(Project.delivered_at.isnot(None)).all()
    )
    lead_days = sum((p.delivered_at - p.created_at).total_seconds() for p in delivered) / 86400.0 if delivered else 0.0

    cost_per_project = (total_expenses / completed_projects) if completed_projects else 0.0
    margin = revenue - total_expenses
    margin_pct = (margin / revenue * 100.0) if revenue else 0.0

    return {
        "total_projects": total_projects,
        "completed_projects": completed_projects,
        "total_clips": total_clips,
        "generated_clips": generated_clips,
        "approved_clips": approved_clips,
        "revenue": revenue,
        "pipeline_value": pipeline,
        "total_expenses": total_expenses,
        "processing_seconds": processing_seconds,
        "job_count": job_count,
        "lead_days": lead_days,
        "cost_per_project": cost_per_project,
        "margin": margin,
        "margin_pct": margin_pct,
        "expense_breakdown": [
            {"category": c, "amount": a, "count": n} for c, a, n in expense_rows
        ],
        "recent_expenses": recent_expenses,
        "projects": db.query(Project).order_by(Project.created_at.desc()).all(),
    }


@router.get("/analytics")
def analytics_page(request: Request, db: Session = Depends(get_db)):
    metrics = compute_metrics(db)
    return render(
        request,
        "analytics.html",
        {
            "page_title": "Insights",
            "m": metrics,
            "sells": results_service.what_sells(db),
            "expense_categories": EXPENSE_CATEGORIES,
        },
    )


@router.post("/analytics/expenses")
async def add_expense(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    category = str(form.get("category", "") or "").strip()
    description = str(form.get("description", "") or "").strip()[:255]
    try:
        amount = float(str(form.get("amount", "0") or "0").replace(",", ""))
    except ValueError:
        amount = 0.0
    if category not in EXPENSE_CATEGORIES:
        return redirect_with("/analytics", err="Choose a valid expense category.")
    if amount <= 0:
        return redirect_with("/analytics", err="Expense amount must be greater than zero.")

    project_id = None
    raw_project = str(form.get("project_id", "") or "")
    if raw_project.isdigit():
        project_id = int(raw_project)
        # A stale <option> (project deleted in another tab) would otherwise
        # raise an FK IntegrityError and 500 the page.
        if db.get(Project, project_id) is None:
            return redirect_with("/analytics", err="That project no longer exists - pick another one.")

    db.add(Expense(category=category, description=description, amount=round(amount, 2), project_id=project_id))
    db.commit()
    return redirect_with("/analytics", msg=f"Expense of PHP {amount:,.2f} recorded under '{category}'.")


@router.post("/analytics/expenses/{expense_id}/delete")
def delete_expense(expense_id: int, db: Session = Depends(get_db)):
    expense = db.get(Expense, expense_id)
    if expense is None:
        return redirect_with("/analytics", err="Expense not found.")
    db.delete(expense)
    db.commit()
    return redirect_with("/analytics", msg="Expense removed.")


@router.get("/api/analytics")
def api_analytics(db: Session = Depends(get_db)):
    metrics = compute_metrics(db)
    metrics.pop("projects", None)
    metrics.pop("recent_expenses", None)
    return metrics
