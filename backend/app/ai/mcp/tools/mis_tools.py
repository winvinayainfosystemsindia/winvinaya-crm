"""
AI Engine & MCP — Comprehensive Read-Only MIS Tools
===================================================

Read-only tools exposing WinVinaya MIS metrics and records across:
- Overview / Executive Dashboard (`get_mis_dashboard`)
- Candidates (`get_candidate_profile`, `get_screening_funnel`)
- Training (`list_training_batches`, `get_batch_attendance`, `get_mock_interview_results`)
- Placement (`list_job_roles`, `get_job_role_pipeline`, `get_interviews_and_offers`, `get_placement_report`)
- CRM Companies (`list_companies`, `get_company_overview`)
- Operations (`get_leave_summary`, `list_tickets`)
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, TYPE_CHECKING

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from app.ai.brain.schemas import ToolDefinition, ToolParameterSchema, ToolResult
from app.ai.mcp.base_tool import BaseTool
from app.ai.mcp.registry import registry
from app.models.candidate import Candidate
from app.models.candidate_assignment import CandidateAssignment
from app.models.candidate_counseling import CandidateCounseling
from app.models.candidate_document import CandidateDocument
from app.models.candidate_screening import CandidateScreening
from app.models.company import Company
from app.models.contact import Contact
from app.models.deal import Deal
from app.models.dsr_leave_application import DSRLeaveApplication
from app.models.job_role import JobRole
from app.models.lead import Lead
from app.models.placement_interview import PlacementInterview
from app.models.placement_mapping import PlacementMapping
from app.models.placement_offer import PlacementOffer
from app.models.ticket import Ticket
from app.models.training_attendance import TrainingAttendance
from app.models.training_batch import TrainingBatch
from app.models.training_candidate_allocation import TrainingCandidateAllocation
from app.models.training_mock_interview import TrainingMockInterview
from app.models.user import User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_ROWS = 50


def _cap_limit(raw_limit: Any, default: int = 25) -> int:
    try:
        val = int(raw_limit) if raw_limit is not None else default
    except (TypeError, ValueError):
        val = default
    return max(1, min(val, MAX_ROWS))


def _parse_date(val: Any) -> date | None:
    if not val:
        return None
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val).strip()[:10])


# ── 1. Executive MIS Dashboard ──────────────────────────────────────────────

class GetMISDashboardTool(BaseTool):
    definition = ToolDefinition(
        name="get_mis_dashboard",
        description=(
            "Get top-level WinVinaya MIS funnel KPIs (registrations, screened, counselled, "
            "training allocations, active batches, job roles, placement mappings, offers, and joined) "
            "with optional start_date and end_date filter (YYYY-MM-DD)."
        ),
        category="candidate",
        is_read_only=True,
        parameters={
            "start_date": ToolParameterSchema(
                type="string",
                description="Optional start date (YYYY-MM-DD) for filtering created_at",
            ),
            "end_date": ToolParameterSchema(
                type="string",
                description="Optional end date (YYYY-MM-DD) for filtering created_at",
            ),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            start_dt = _parse_date(params.get("start_date"))
            end_dt = _parse_date(params.get("end_date"))

            def _apply_window(stmt, col):
                if start_dt:
                    stmt = stmt.where(func.date(col) >= start_dt)
                if end_dt:
                    stmt = stmt.where(func.date(col) <= end_dt)
                return stmt

            cand_q = _apply_window(
                select(func.count(Candidate.id)).where(Candidate.is_deleted == False),
                Candidate.created_at,
            )
            total_registered = (await db.execute(cand_q)).scalar() or 0

            scr_q = _apply_window(
                select(CandidateScreening.status, func.count(CandidateScreening.id))
                .where(CandidateScreening.is_deleted == False)
                .group_by(CandidateScreening.status),
                CandidateScreening.created_at,
            )
            screening_by_status = {
                (r[0] or "Unspecified"): r[1] for r in (await db.execute(scr_q)).all()
            }

            coun_q = _apply_window(
                select(CandidateCounseling.status, func.count(CandidateCounseling.id))
                .where(CandidateCounseling.is_deleted == False)
                .group_by(CandidateCounseling.status),
                CandidateCounseling.created_at,
            )
            counseling_by_status = {
                (r[0] or "pending"): r[1] for r in (await db.execute(coun_q)).all()
            }

            alloc_q = _apply_window(
                select(TrainingCandidateAllocation.status, func.count(TrainingCandidateAllocation.id))
                .where(TrainingCandidateAllocation.is_deleted == False)
                .group_by(TrainingCandidateAllocation.status),
                TrainingCandidateAllocation.created_at,
            )
            training_by_status = {
                (r[0] or "allocated"): r[1] for r in (await db.execute(alloc_q)).all()
            }

            batch_q = (
                select(TrainingBatch.status, func.count(TrainingBatch.id))
                .where(TrainingBatch.is_deleted == False)
                .group_by(TrainingBatch.status)
            )
            batches_by_status = {
                (r[0] or "planned"): r[1] for r in (await db.execute(batch_q)).all()
            }

            jr_q = (
                select(JobRole.status, func.count(JobRole.id))
                .where(JobRole.is_deleted == False)
                .group_by(JobRole.status)
            )
            job_roles_by_status = {
                (str(r[0].value if hasattr(r[0], "value") else r[0])): r[1]
                for r in (await db.execute(jr_q)).all()
            }

            pm_q = _apply_window(
                select(PlacementMapping.status, func.count(PlacementMapping.id))
                .where(and_(PlacementMapping.is_deleted == False, PlacementMapping.is_active == True))
                .group_by(PlacementMapping.status),
                PlacementMapping.mapped_at,
            )
            placement_by_stage = {
                (str(r[0].value if hasattr(r[0], "value") else r[0])): r[1]
                for r in (await db.execute(pm_q)).all()
            }

            offers_count = (
                await db.execute(
                    _apply_window(
                        select(func.count(PlacementOffer.id)).where(PlacementOffer.is_deleted == False),
                        PlacementOffer.created_at,
                    )
                )
            ).scalar() or 0

            joined_count = placement_by_stage.get("joined", 0)

            data = {
                "window": {
                    "start_date": str(start_dt) if start_dt else None,
                    "end_date": str(end_dt) if end_dt else None,
                },
                "candidates_registered": total_registered,
                "screening": {
                    "total_screened": sum(screening_by_status.values()),
                    "by_status": screening_by_status,
                },
                "counseling": {
                    "total_counselled": sum(counseling_by_status.values()),
                    "by_status": counseling_by_status,
                },
                "training": {
                    "total_allocations": sum(training_by_status.values()),
                    "allocations_by_status": training_by_status,
                    "batches_by_status": batches_by_status,
                },
                "placement": {
                    "job_roles_by_status": job_roles_by_status,
                    "active_mappings": sum(placement_by_stage.values()),
                    "mappings_by_stage": placement_by_stage,
                    "total_offers": offers_count,
                    "total_joined": joined_count,
                },
            }
            return ToolResult(
                success=True,
                message=(
                    f"MIS Dashboard: {total_registered} registered, "
                    f"{sum(screening_by_status.values())} screened, "
                    f"{sum(training_by_status.values())} trained/allocated, "
                    f"{offers_count} offers, {joined_count} joined."
                ),
                data=data,
            )
        except Exception as e:
            logger.exception("Error in get_mis_dashboard")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── 2. Candidate Profile Timeline ───────────────────────────────────────────

class GetCandidateProfileTool(BaseTool):
    definition = ToolDefinition(
        name="get_candidate_profile",
        description=(
            "Get full 360-degree profile and timeline for a candidate (registration, disability, "
            "education, screening, counseling, training batches, mock interviews, and placement mappings) "
            "by candidate_id, email, or name."
        ),
        category="candidate",
        is_read_only=True,
        parameters={
            "candidate_id": ToolParameterSchema(type="integer", description="Candidate numeric ID"),
            "email": ToolParameterSchema(type="string", description="Candidate email address"),
            "name": ToolParameterSchema(type="string", description="Candidate name (partial match)"),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            cid = params.get("candidate_id")
            email = params.get("email")
            name = params.get("name")

            if not any([cid, email, name]):
                return ToolResult(
                    success=False,
                    message="Provide at least one of: candidate_id, email, or name.",
                    error="MISSING_FILTER",
                )

            stmt = select(Candidate).where(Candidate.is_deleted == False)
            if cid is not None:
                stmt = stmt.where(Candidate.id == int(cid))
            elif email:
                stmt = stmt.where(func.lower(Candidate.email) == email.strip().lower())
            elif name:
                stmt = stmt.where(Candidate.name.ilike(f"%{name.strip()}%"))

            candidates = (await db.execute(stmt.limit(5))).scalars().all()
            if not candidates:
                return ToolResult(success=True, message="No matching candidate found.", data={"candidates": []})

            cand = candidates[0]

            screener_user = aliased(User)
            scr_row = (
                await db.execute(
                    select(CandidateScreening, screener_user.full_name, screener_user.email)
                    .outerjoin(screener_user, screener_user.id == CandidateScreening.screened_by_id)
                    .where(
                        and_(CandidateScreening.candidate_id == cand.id, CandidateScreening.is_deleted == False)
                    )
                )
            ).first()
            scr, scr_user_name, scr_user_email = scr_row if scr_row else (None, None, None)

            counselor_user = aliased(User)
            coun_row = (
                await db.execute(
                    select(CandidateCounseling, counselor_user.full_name, counselor_user.email)
                    .outerjoin(counselor_user, counselor_user.id == CandidateCounseling.counselor_id)
                    .where(
                        and_(CandidateCounseling.candidate_id == cand.id, CandidateCounseling.is_deleted == False)
                    )
                )
            ).first()
            coun, coun_user_name, coun_user_email = coun_row if coun_row else (None, None, None)

            doc_uploader = aliased(User)
            doc_rows = (
                await db.execute(
                    select(CandidateDocument, doc_uploader.full_name, doc_uploader.email)
                    .outerjoin(doc_uploader, doc_uploader.id == CandidateDocument.uploaded_by_id)
                    .where(
                        and_(
                            CandidateDocument.candidate_id == cand.id,
                            CandidateDocument.is_deleted == False,
                            CandidateDocument.is_active == True,
                        )
                    )
                    .order_by(CandidateDocument.id.desc())
                )
            ).all()

            assigned_user = aliased(User)
            assigned_by_user = aliased(User)
            assign_row = (
                await db.execute(
                    select(
                        CandidateAssignment,
                        assigned_user.full_name,
                        assigned_user.email,
                        assigned_by_user.full_name,
                    )
                    .outerjoin(assigned_user, assigned_user.id == CandidateAssignment.user_id)
                    .outerjoin(assigned_by_user, assigned_by_user.id == CandidateAssignment.assigned_by_id)
                    .where(
                        and_(
                            CandidateAssignment.candidate_id == cand.id,
                            CandidateAssignment.is_deleted == False,
                        )
                    )
                )
            ).first()
            assign_obj, assign_to_name, assign_to_email, assign_by_name = (
                assign_row if assign_row else (None, None, None, None)
            )

            batch_owner = aliased(User)
            alloc_rows = (
                await db.execute(
                    select(TrainingCandidateAllocation, TrainingBatch, batch_owner.full_name, batch_owner.email)
                    .join(TrainingBatch, TrainingBatch.id == TrainingCandidateAllocation.batch_id)
                    .outerjoin(batch_owner, batch_owner.id == TrainingBatch.owner_id)
                    .where(
                        and_(
                            TrainingCandidateAllocation.candidate_id == cand.id,
                            TrainingCandidateAllocation.is_deleted == False,
                        )
                    )
                )
            ).all()

            mock_interviewer = aliased(User)
            mock_rows = (
                await db.execute(
                    select(TrainingMockInterview, mock_interviewer.full_name, mock_interviewer.email)
                    .outerjoin(mock_interviewer, mock_interviewer.id == TrainingMockInterview.interviewer_id)
                    .where(
                        and_(
                            TrainingMockInterview.candidate_id == cand.id,
                            TrainingMockInterview.is_deleted == False,
                        )
                    )
                )
            ).all()

            mapper_user = aliased(User)
            pm_rows = (
                await db.execute(
                    select(PlacementMapping, JobRole, Company, mapper_user.full_name, mapper_user.email)
                    .join(JobRole, JobRole.id == PlacementMapping.job_role_id)
                    .join(Company, Company.id == JobRole.company_id)
                    .outerjoin(mapper_user, mapper_user.id == PlacementMapping.mapped_by_id)
                    .where(
                        and_(
                            PlacementMapping.candidate_id == cand.id,
                            PlacementMapping.is_deleted == False,
                        )
                    )
                )
            ).all()

            profile = {
                "id": cand.id,
                "public_id": str(cand.public_id),
                "name": cand.name,
                "gender": cand.gender,
                "email": cand.email,
                "phone": cand.phone,
                "whatsapp_number": cand.whatsapp_number,
                "dob": str(cand.dob) if cand.dob else None,
                "city": cand.city,
                "district": cand.district,
                "state": cand.state,
                "disability_details": cand.disability_details,
                "education_details": cand.education_details,
                "work_experience": cand.work_experience,
                "guardian_details": cand.guardian_details,
                "other": cand.other,
                "registered_at": str(cand.created_at),
                "updated_at": str(cand.updated_at),
                "sourcing_assignment": (
                    {
                        "assigned_to_id": assign_obj.user_id,
                        "assigned_to_name": assign_to_name,
                        "assigned_to_email": assign_to_email,
                        "assigned_by_id": assign_obj.assigned_by_id,
                        "assigned_by_name": assign_by_name,
                        "assigned_at": str(assign_obj.assigned_at) if assign_obj.assigned_at else None,
                    }
                    if assign_obj
                    else None
                ),
                "screening": (
                    {
                        "id": scr.id,
                        "status": scr.status,
                        "consent_status": scr.consent_status,
                        "consent_at": str(scr.consent_at) if scr.consent_at else None,
                        "screened_by_id": scr.screened_by_id,
                        "screened_by_name": scr_user_name,
                        "screened_by_email": scr_user_email,
                        "skills": scr.skills,
                        "previous_training": scr.previous_training,
                        "documents_upload": scr.documents_upload,
                        "family_details": scr.family_details,
                        "others": scr.others,
                        "created_at": str(scr.created_at),
                        "updated_at": str(scr.updated_at),
                    }
                    if scr
                    else None
                ),
                "counseling": (
                    {
                        "id": coun.id,
                        "status": coun.status,
                        "counselor_id": coun.counselor_id,
                        "counselor_name": coun.counselor_name or coun_user_name,
                        "counselor_email": coun_user_email,
                        "counseling_date": str(coun.counseling_date) if coun.counseling_date else None,
                        "skills": coun.skills,
                        "feedback": coun.feedback,
                        "questions": coun.questions,
                        "workexperience": coun.workexperience,
                        "others": coun.others,
                        "suitable_job_roles": coun.suitable_job_roles,
                        "sub_status": coun.sub_status,
                        "created_at": str(coun.created_at),
                        "updated_at": str(coun.updated_at),
                    }
                    if coun
                    else None
                ),
                "documents": [
                    {
                        "id": d.id,
                        "document_type": d.document_type,
                        "document_name": d.document_name,
                        "document_source": d.document_source,
                        "mime_type": d.mime_type,
                        "file_size": d.file_size,
                        "uploaded_by_id": d.uploaded_by_id,
                        "uploaded_by_name": d_uname,
                        "uploaded_by_email": d_uemail,
                        "created_at": str(d.created_at),
                    }
                    for d, d_uname, d_uemail in doc_rows
                ],
                "training_batches": [
                    {
                        "batch_id": b.id,
                        "batch_name": b.batch_name,
                        "batch_status": b.status,
                        "owner_id": b.owner_id,
                        "owner_name": b_oname,
                        "owner_email": b_oemail,
                        "allocation_status": a.status,
                        "is_dropout": a.is_dropout,
                        "dropout_remark": a.dropout_remark,
                    }
                    for a, b, b_oname, b_oemail in alloc_rows
                ],
                "mock_interviews": [
                    {
                        "id": m.id,
                        "batch_id": m.batch_id,
                        "interviewer_id": m.interviewer_id,
                        "interviewer_name": m.interviewer_name or m_iname,
                        "interviewer_email": m_iemail,
                        "interview_type": m.interview_type,
                        "interview_category": m.interview_category,
                        "interview_date": str(m.interview_date),
                        "overall_rating": m.overall_rating,
                        "status": m.status,
                        "feedback": m.feedback,
                        "skills": m.skills,
                        "others": m.others,
                        "created_at": str(m.created_at),
                    }
                    for m, m_iname, m_iemail in mock_rows
                ],
                "placement_mappings": [
                    {
                        "mapping_id": pm.id,
                        "job_role_id": jr.id,
                        "job_title": jr.title,
                        "company_name": comp.name,
                        "stage": str(pm.status.value if hasattr(pm.status, "value") else pm.status),
                        "priority": pm.priority,
                        "match_score": pm.match_score,
                        "is_active": pm.is_active,
                        "notes": pm.notes,
                        "mapped_by_id": pm.mapped_by_id,
                        "mapped_by_name": pm_mname,
                        "mapped_by_email": pm_memail,
                        "mapped_at": str(pm.mapped_at),
                        "updated_at": str(pm.updated_at),
                    }
                    for pm, jr, comp, pm_mname, pm_memail in pm_rows
                ],
            }

            return ToolResult(
                success=True,
                message=f"Retrieved profile for candidate '{cand.name}' (ID {cand.id}).",
                data={
                    "profile": profile,
                    "other_matches": [
                        {"id": c.id, "name": c.name, "email": c.email, "city": c.city}
                        for c in candidates[1:]
                    ],
                },
            )
        except Exception as e:
            logger.exception("Error in get_candidate_profile")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── 3. Screening & Counseling Funnel ────────────────────────────────────────

class GetScreeningFunnelTool(BaseTool):
    definition = ToolDefinition(
        name="get_screening_funnel",
        description=(
            "Get candidate screening and counseling funnel metrics: total registered, not yet screened, "
            "screening status breakdown, consent breakdown, counseling status breakdown, per-staff breakdowns "
            "(`screening_by_staff` and `counseling_by_staff`), full-dataset Reason / Classification breakdowns "
            "(`screening_by_reason`, `rejected_reason_summary`, `rejected_reason_by_staff`, and "
            "`in_progress_reason_by_staff`), full-dataset unscreened/not-screened breakdowns "
            "(`unscreened_summary` and `unscreened_by_staff`), AND full-dataset field-level completeness audits "
            "for all Completed & Selected screening records (`completed_selected_completeness` and "
            "`completed_selected_completeness_by_staff`)."
        ),
        category="candidate",
        is_read_only=True,
        parameters={
            "start_date": ToolParameterSchema(
                type="string",
                description="Optional start date filter (YYYY-MM-DD) applied to created_at",
            ),
            "end_date": ToolParameterSchema(
                type="string",
                description="Optional end date filter (YYYY-MM-DD) applied to created_at",
            ),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            start_dt = _parse_date(params.get("start_date"))
            end_dt = _parse_date(params.get("end_date"))

            cand_cond = [Candidate.is_deleted == False]
            scr_cond = [CandidateScreening.is_deleted == False]
            coun_cond = [CandidateCounseling.is_deleted == False]
            if start_dt:
                cand_cond.append(func.date(Candidate.created_at) >= start_dt)
                scr_cond.append(func.date(CandidateScreening.created_at) >= start_dt)
                coun_cond.append(func.date(CandidateCounseling.created_at) >= start_dt)
            if end_dt:
                cand_cond.append(func.date(Candidate.created_at) <= end_dt)
                scr_cond.append(func.date(CandidateScreening.created_at) <= end_dt)
                coun_cond.append(func.date(CandidateCounseling.created_at) <= end_dt)

            total_cand = (
                await db.execute(select(func.count(Candidate.id)).where(and_(*cand_cond)))
            ).scalar() or 0

            scr_rows = (
                await db.execute(
                    select(CandidateScreening.status, func.count(CandidateScreening.id))
                    .where(and_(*scr_cond))
                    .group_by(CandidateScreening.status)
                )
            ).all()
            screening_counts = {(r[0] or "In Progress"): r[1] for r in scr_rows}
            total_screened = sum(screening_counts.values())

            consent_rows = (
                await db.execute(
                    select(CandidateScreening.consent_status, func.count(CandidateScreening.id))
                    .where(and_(*scr_cond))
                    .group_by(CandidateScreening.consent_status)
                )
            ).all()
            consent_counts = {(r[0] or "None"): r[1] for r in consent_rows}

            coun_rows = (
                await db.execute(
                    select(CandidateCounseling.status, func.count(CandidateCounseling.id))
                    .where(and_(*coun_cond))
                    .group_by(CandidateCounseling.status)
                )
            ).all()
            counseling_counts = {(r[0] or "pending"): r[1] for r in coun_rows}

            scr_user = aliased(User)
            scr_staff_rows = (
                await db.execute(
                    select(
                        CandidateScreening.screened_by_id,
                        scr_user.full_name,
                        scr_user.email,
                        CandidateScreening.status,
                        func.count(CandidateScreening.id),
                    )
                    .outerjoin(scr_user, scr_user.id == CandidateScreening.screened_by_id)
                    .where(and_(*scr_cond))
                    .group_by(
                        CandidateScreening.screened_by_id,
                        scr_user.full_name,
                        scr_user.email,
                        CandidateScreening.status,
                    )
                )
            ).all()
            scr_staff_map: dict[Any, dict[str, Any]] = {}
            for uid, uname, uemail, st, cnt in scr_staff_rows:
                key = uid if uid is not None else "__unattributed__"
                entry = scr_staff_map.setdefault(
                    key,
                    {
                        "staff_id": uid,
                        "staff_name": uname or ("Unattributed (NULL)" if uid is None else f"User #{uid}"),
                        "staff_email": uemail,
                        "total": 0,
                        "by_status": {},
                    },
                )
                st_label = st or "In Progress"
                entry["total"] += cnt
                entry["by_status"][st_label] = entry["by_status"].get(st_label, 0) + cnt
            screening_by_staff = sorted(scr_staff_map.values(), key=lambda x: x["total"], reverse=True)

            coun_user = aliased(User)
            coun_staff_rows = (
                await db.execute(
                    select(
                        CandidateCounseling.counselor_id,
                        CandidateCounseling.counselor_name,
                        coun_user.full_name,
                        coun_user.email,
                        CandidateCounseling.status,
                        func.count(CandidateCounseling.id),
                    )
                    .outerjoin(coun_user, coun_user.id == CandidateCounseling.counselor_id)
                    .where(and_(*coun_cond))
                    .group_by(
                        CandidateCounseling.counselor_id,
                        CandidateCounseling.counselor_name,
                        coun_user.full_name,
                        coun_user.email,
                        CandidateCounseling.status,
                    )
                )
            ).all()
            coun_staff_map: dict[Any, dict[str, Any]] = {}
            for uid, free_name, uname, uemail, st, cnt in coun_staff_rows:
                display_name = uname or free_name or ("Unattributed (NULL)" if uid is None else f"User #{uid}")
                key = (uid, display_name)
                entry = coun_staff_map.setdefault(
                    key,
                    {
                        "staff_id": uid,
                        "staff_name": display_name,
                        "staff_email": uemail,
                        "total": 0,
                        "by_status": {},
                    },
                )
                st_label = st or "pending"
                entry["total"] += cnt
                entry["by_status"][st_label] = entry["by_status"].get(st_label, 0) + cnt
            counseling_by_staff = sorted(coun_staff_map.values(), key=lambda x: x["total"], reverse=True)

            # Full-dataset Reason / Classification breakdown (from others JSON, never capped at 50 rows)
            def _clean_text(val: Any) -> str | None:
                if val is None:
                    return None
                s = str(val).strip()
                return s if s else None

            reason_user = aliased(User)
            reason_rows = (
                await db.execute(
                    select(
                        CandidateScreening.screened_by_id,
                        reason_user.full_name,
                        reason_user.email,
                        CandidateScreening.status,
                        CandidateScreening.others,
                    )
                    .outerjoin(reason_user, reason_user.id == CandidateScreening.screened_by_id)
                    .where(and_(*scr_cond))
                )
            ).all()

            raw_by_reason: dict[str, dict[str, int]] = {}
            status_has_reason: dict[str, bool] = {}

            rej_reason_counts: dict[str, int] = {}
            rej_total = 0
            rej_blank = 0
            rej_blank_with_comments = 0
            rej_blank_no_comments = 0
            rej_staff_map: dict[Any, dict[str, Any]] = {}

            ip_staff_map: dict[Any, dict[str, Any]] = {}

            for uid, uname, uemail, st, others in reason_rows:
                st_label = st or "In Progress"
                st_low = st_label.strip().lower()
                others_dict = others if isinstance(others, dict) else {}
                reason_val = _clean_text(others_dict.get("reason"))
                comment_val = _clean_text(others_dict.get("comments"))
                r_label = reason_val if reason_val is not None else "(Blank / Missing)"
                if reason_val is not None:
                    status_has_reason[st_label] = True

                r_bucket = raw_by_reason.setdefault(st_label, {})
                r_bucket[r_label] = r_bucket.get(r_label, 0) + 1

                staff_name = uname or ("Unattributed (NULL)" if uid is None else f"User #{uid}")
                s_key = (uid, staff_name, uemail)

                if st_low == "rejected":
                    rej_total += 1
                    rej_reason_counts[r_label] = rej_reason_counts.get(r_label, 0) + 1
                    s_entry = rej_staff_map.setdefault(
                        s_key,
                        {
                            "staff_id": uid,
                            "staff_name": staff_name,
                            "staff_email": uemail,
                            "total_rejected": 0,
                            "blank_reason_count": 0,
                            "blank_reason_with_comments": 0,
                            "blank_reason_no_comments": 0,
                            "by_reason": {},
                        },
                    )
                    s_entry["total_rejected"] += 1
                    s_entry["by_reason"][r_label] = s_entry["by_reason"].get(r_label, 0) + 1
                    if reason_val is None:
                        rej_blank += 1
                        s_entry["blank_reason_count"] += 1
                        if comment_val is not None:
                            rej_blank_with_comments += 1
                            s_entry["blank_reason_with_comments"] += 1
                        else:
                            rej_blank_no_comments += 1
                            s_entry["blank_reason_no_comments"] += 1
                elif st_low in ("in progress", "in_progress"):
                    ip_entry = ip_staff_map.setdefault(
                        s_key,
                        {
                            "staff_id": uid,
                            "staff_name": staff_name,
                            "staff_email": uemail,
                            "total_in_progress": 0,
                            "blank_reason_count": 0,
                            "by_reason": {},
                        },
                    )
                    ip_entry["total_in_progress"] += 1
                    ip_entry["by_reason"][r_label] = ip_entry["by_reason"].get(r_label, 0) + 1
                    if reason_val is None:
                        ip_entry["blank_reason_count"] += 1

            screening_by_reason: dict[str, dict[str, int]] = {}
            for st_label, counts in raw_by_reason.items():
                st_low = st_label.strip().lower()
                if status_has_reason.get(st_label) or st_low in ("rejected", "in progress", "in_progress"):
                    screening_by_reason[st_label] = dict(
                        sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
                    )

            rejected_reason_summary = {
                "total_rejected": rej_total,
                "blank_reason_count": rej_blank,
                "blank_reason_with_comments": rej_blank_with_comments,
                "blank_reason_no_comments": rej_blank_no_comments,
                "by_reason": dict(sorted(rej_reason_counts.items(), key=lambda kv: kv[1], reverse=True)),
            }

            rejected_reason_by_staff = []
            for s_entry in rej_staff_map.values():
                s_entry["by_reason"] = dict(
                    sorted(s_entry["by_reason"].items(), key=lambda kv: kv[1], reverse=True)
                )
                rejected_reason_by_staff.append(s_entry)
            rejected_reason_by_staff.sort(key=lambda x: x["total_rejected"], reverse=True)

            in_progress_reason_by_staff = []
            for ip_entry in ip_staff_map.values():
                ip_entry["by_reason"] = dict(
                    sorted(ip_entry["by_reason"].items(), key=lambda kv: kv[1], reverse=True)
                )
                in_progress_reason_by_staff.append(ip_entry)
            in_progress_reason_by_staff.sort(key=lambda x: x["total_in_progress"], reverse=True)

            # Full-dataset Unscreened / Not Screened breakdown (assigned vs unassigned + registration dates)
            def _to_naive_utc(dt: Any) -> datetime | None:
                if dt is None:
                    return None
                if isinstance(dt, datetime):
                    if dt.tzinfo is not None:
                        return dt.astimezone(timezone.utc).replace(tzinfo=None)
                    return dt
                return None

            def _age_bucket(days: int) -> str:
                if days <= 7:
                    return "0_7_days"
                if days <= 30:
                    return "8_30_days"
                if days <= 90:
                    return "31_90_days"
                return "over_90_days"

            now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
            unscr_u = aliased(User)
            unscr_rows = (
                await db.execute(
                    select(
                        Candidate.id,
                        Candidate.created_at,
                        CandidateAssignment.user_id,
                        CandidateAssignment.assigned_at,
                        unscr_u.full_name,
                        unscr_u.email,
                    )
                    .outerjoin(
                        CandidateScreening,
                        and_(
                            CandidateScreening.candidate_id == Candidate.id,
                            CandidateScreening.is_deleted == False,
                        ),
                    )
                    .outerjoin(
                        CandidateAssignment,
                        and_(
                            CandidateAssignment.candidate_id == Candidate.id,
                            CandidateAssignment.is_deleted == False,
                        ),
                    )
                    .outerjoin(unscr_u, unscr_u.id == CandidateAssignment.user_id)
                    .where(and_(*cand_cond, CandidateScreening.id.is_(None)))
                )
            ).all()

            unscr_total = len(unscr_rows)
            unscr_assigned = 0
            unscr_unassigned = 0
            unscr_age_buckets = {
                "0_7_days": 0,
                "8_30_days": 0,
                "31_90_days": 0,
                "over_90_days": 0,
            }
            unscr_by_month: dict[str, dict[str, int]] = {}
            unscr_by_date: dict[str, dict[str, int]] = {}
            oldest_reg: datetime | None = None
            newest_reg: datetime | None = None
            unscr_staff_map: dict[Any, dict[str, Any]] = {}

            for _cid, c_created, asg_uid, asg_at, asg_name, asg_email in unscr_rows:
                is_assigned = asg_uid is not None
                if is_assigned:
                    unscr_assigned += 1
                else:
                    unscr_unassigned += 1

                reg_dt = _to_naive_utc(c_created)
                asg_dt = _to_naive_utc(asg_at)
                if reg_dt is not None:
                    if oldest_reg is None or reg_dt < oldest_reg:
                        oldest_reg = reg_dt
                    if newest_reg is None or reg_dt > newest_reg:
                        newest_reg = reg_dt
                    age_days = max(0, (now_naive - reg_dt).days)
                    bucket = _age_bucket(age_days)
                    unscr_age_buckets[bucket] += 1

                    m_key = reg_dt.strftime("%Y-%m")
                    d_key = reg_dt.strftime("%Y-%m-%d")
                    m_entry = unscr_by_month.setdefault(m_key, {"total": 0, "assigned": 0, "unassigned": 0})
                    d_entry = unscr_by_date.setdefault(d_key, {"total": 0, "assigned": 0, "unassigned": 0})
                    m_entry["total"] += 1
                    d_entry["total"] += 1
                    if is_assigned:
                        m_entry["assigned"] += 1
                        d_entry["assigned"] += 1
                    else:
                        m_entry["unassigned"] += 1
                        d_entry["unassigned"] += 1
                else:
                    bucket = None
                    m_key = None

                s_name = asg_name or ("Unassigned (No Staff)" if not is_assigned else f"User #{asg_uid}")
                s_key = (asg_uid, s_name, asg_email)
                su_entry = unscr_staff_map.setdefault(
                    s_key,
                    {
                        "staff_id": asg_uid,
                        "staff_name": s_name,
                        "staff_email": asg_email,
                        "total_unscreened": 0,
                        "_oldest_reg": None,
                        "_newest_reg": None,
                        "_oldest_asg": None,
                        "_newest_asg": None,
                        "age_buckets": {
                            "0_7_days": 0,
                            "8_30_days": 0,
                            "31_90_days": 0,
                            "over_90_days": 0,
                        },
                        "by_registered_month": {},
                    },
                )
                su_entry["total_unscreened"] += 1
                if bucket is not None:
                    su_entry["age_buckets"][bucket] += 1
                if m_key is not None:
                    su_entry["by_registered_month"][m_key] = su_entry["by_registered_month"].get(m_key, 0) + 1
                if reg_dt is not None:
                    if su_entry["_oldest_reg"] is None or reg_dt < su_entry["_oldest_reg"]:
                        su_entry["_oldest_reg"] = reg_dt
                    if su_entry["_newest_reg"] is None or reg_dt > su_entry["_newest_reg"]:
                        su_entry["_newest_reg"] = reg_dt
                if asg_dt is not None:
                    if su_entry["_oldest_asg"] is None or asg_dt < su_entry["_oldest_asg"]:
                        su_entry["_oldest_asg"] = asg_dt
                    if su_entry["_newest_asg"] is None or asg_dt > su_entry["_newest_asg"]:
                        su_entry["_newest_asg"] = asg_dt

            unscreened_summary = {
                "total_unscreened": unscr_total,
                "assigned_count": unscr_assigned,
                "unassigned_count": unscr_unassigned,
                "oldest_registered_at": oldest_reg.isoformat() if oldest_reg else None,
                "newest_registered_at": newest_reg.isoformat() if newest_reg else None,
                "age_buckets": unscr_age_buckets,
                "by_registered_month": dict(sorted(unscr_by_month.items())),
                "by_registered_date": dict(sorted(unscr_by_date.items())),
            }

            unscreened_by_staff = []
            for su_entry in unscr_staff_map.values():
                unscreened_by_staff.append(
                    {
                        "staff_id": su_entry["staff_id"],
                        "staff_name": su_entry["staff_name"],
                        "staff_email": su_entry["staff_email"],
                        "total_unscreened": su_entry["total_unscreened"],
                        "oldest_registered_at": (
                            su_entry["_oldest_reg"].isoformat() if su_entry["_oldest_reg"] else None
                        ),
                        "newest_registered_at": (
                            su_entry["_newest_reg"].isoformat() if su_entry["_newest_reg"] else None
                        ),
                        "oldest_assigned_at": (
                            su_entry["_oldest_asg"].isoformat() if su_entry["_oldest_asg"] else None
                        ),
                        "newest_assigned_at": (
                            su_entry["_newest_asg"].isoformat() if su_entry["_newest_asg"] else None
                        ),
                        "age_buckets": su_entry["age_buckets"],
                        "by_registered_month": dict(sorted(su_entry["by_registered_month"].items())),
                    }
                )
            unscreened_by_staff.sort(key=lambda x: x["total_unscreened"], reverse=True)

            # Full-dataset field-level completeness audit for all Completed & Selected screening records
            from app.ai.mcp.tools.audit_tools import (
                _load_dynamic_fields,
                evaluate_screening_record,
                summarize_screening_field_completeness,
            )

            cs_req_dyn, cs_opt_dyn = await _load_dynamic_fields(db, "screening")
            cs_user = aliased(User)
            cs_rows = (
                await db.execute(
                    select(
                        CandidateScreening,
                        Candidate.disability_details,
                        cs_user.full_name,
                        cs_user.email,
                        CandidateCounseling.status,
                    )
                    .join(Candidate, Candidate.id == CandidateScreening.candidate_id)
                    .outerjoin(cs_user, cs_user.id == CandidateScreening.screened_by_id)
                    .outerjoin(
                        CandidateCounseling,
                        and_(
                            CandidateCounseling.candidate_id == CandidateScreening.candidate_id,
                            CandidateCounseling.is_deleted == False,
                        ),
                    )
                    .where(
                        and_(
                            *scr_cond,
                            func.lower(func.coalesce(CandidateScreening.status, "")).in_(["completed", "selected"]),
                        )
                    )
                )
            ).all()

            cs_cand_ids = list({r[0].candidate_id for r in cs_rows})
            cs_doc_map: dict[int, set[str]] = {}
            if cs_cand_ids:
                cs_doc_rows = (
                    await db.execute(
                        select(CandidateDocument.candidate_id, CandidateDocument.document_type).where(
                            and_(
                                CandidateDocument.candidate_id.in_(cs_cand_ids),
                                CandidateDocument.is_deleted == False,
                                CandidateDocument.is_active == True,
                            )
                        )
                    )
                ).all()
                for d_cid, d_type in cs_doc_rows:
                    if d_type:
                        cs_doc_map.setdefault(d_cid, set()).add(str(d_type).strip().lower())

            cs_by_status: dict[str, int] = {}
            cs_issue_counts: dict[str, int] = {}
            cs_field_checks: list[dict[str, str]] = []
            cs_staff_map: dict[Any, dict[str, Any]] = {}
            cs_coun_selected = 0
            cs_complete = 0
            cs_incomplete = 0

            for scr_obj, c_dis, s_uname, s_uemail, coun_st in cs_rows:
                st_label = scr_obj.status or "Completed"
                cs_by_status[st_label] = cs_by_status.get(st_label, 0) + 1
                if (coun_st or "").strip().lower() == "selected":
                    cs_coun_selected += 1

                issues, fchecks = evaluate_screening_record(
                    scr_obj,
                    c_dis,
                    cs_doc_map.get(scr_obj.candidate_id, set()),
                    cs_req_dyn,
                    cs_opt_dyn,
                )
                cs_field_checks.append(fchecks)

                s_name = s_uname or (
                    "Unattributed (NULL)" if scr_obj.screened_by_id is None else f"User #{scr_obj.screened_by_id}"
                )
                s_key = (scr_obj.screened_by_id, s_name, s_uemail)
                s_entry = cs_staff_map.setdefault(
                    s_key,
                    {
                        "staff_id": scr_obj.screened_by_id,
                        "staff_name": s_name,
                        "staff_email": s_uemail,
                        "total_records": 0,
                        "fully_complete_count": 0,
                        "incomplete_count": 0,
                        "completeness_rate_pct": 0.0,
                        "issue_breakdown": {},
                    },
                )
                s_entry["total_records"] += 1
                if issues:
                    cs_incomplete += 1
                    s_entry["incomplete_count"] += 1
                    for iss in issues:
                        cs_issue_counts[iss] = cs_issue_counts.get(iss, 0) + 1
                        s_entry["issue_breakdown"][iss] = s_entry["issue_breakdown"].get(iss, 0) + 1
                else:
                    cs_complete += 1
                    s_entry["fully_complete_count"] += 1

            cs_total = len(cs_rows)
            completed_selected_completeness = {
                "total_completed_and_selected": cs_total,
                "by_status": cs_by_status,
                "counseling_selected_count": cs_coun_selected,
                "fully_complete_count": cs_complete,
                "incomplete_count": cs_incomplete,
                "completeness_rate_pct": round((cs_complete / cs_total) * 100.0, 1) if cs_total > 0 else 100.0,
                "missing_by_field": summarize_screening_field_completeness(cs_field_checks),
                "issue_counts": dict(sorted(cs_issue_counts.items(), key=lambda kv: kv[1], reverse=True)),
            }

            completed_selected_completeness_by_staff = []
            for s_entry in cs_staff_map.values():
                tot = s_entry["total_records"]
                s_entry["completeness_rate_pct"] = (
                    round((s_entry["fully_complete_count"] / tot) * 100.0, 1) if tot > 0 else 100.0
                )
                s_entry["issue_breakdown"] = dict(
                    sorted(s_entry["issue_breakdown"].items(), key=lambda kv: kv[1], reverse=True)
                )
                completed_selected_completeness_by_staff.append(s_entry)
            completed_selected_completeness_by_staff.sort(
                key=lambda x: (x["incomplete_count"], x["total_records"]), reverse=True
            )

            return ToolResult(
                success=True,
                message=(
                    f"Funnel: {total_cand} registered, {total_screened} screened "
                    f"({unscr_total} unscreened: {unscr_assigned} assigned, {unscr_unassigned} unassigned), "
                    f"{sum(counseling_counts.values())} counselled."
                ),
                data={
                    "total_registered": total_cand,
                    "total_screened": total_screened,
                    "unscreened": unscr_total,
                    "screening_by_status": screening_counts,
                    "consent_by_status": consent_counts,
                    "counseling_by_status": counseling_counts,
                    "screening_by_staff": screening_by_staff,
                    "counseling_by_staff": counseling_by_staff,
                    "screening_by_reason": screening_by_reason,
                    "rejected_reason_summary": rejected_reason_summary,
                    "rejected_reason_by_staff": rejected_reason_by_staff,
                    "in_progress_reason_by_staff": in_progress_reason_by_staff,
                    "unscreened_summary": unscreened_summary,
                    "unscreened_by_staff": unscreened_by_staff,
                    "completed_selected_completeness": completed_selected_completeness,
                    "completed_selected_completeness_by_staff": completed_selected_completeness_by_staff,
                },
            )
        except Exception as e:
            logger.exception("Error in get_screening_funnel")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── 4. Training Batches & Attendance & Mock Interviews ──────────────────────

class ListTrainingBatchesTool(BaseTool):
    definition = ToolDefinition(
        name="list_training_batches",
        description=(
            "List training batches with status, start/close dates, disability types, and candidate counts "
            "(allocated, in_training, completed, dropped_out, placed)."
        ),
        category="training",
        is_read_only=True,
        parameters={
            "status": ToolParameterSchema(
                type="string",
                description="Optional batch status filter (e.g., 'planned', 'ongoing', 'running', 'completed')",
            ),
            "search": ToolParameterSchema(
                type="string",
                description="Optional search term matching batch_name",
            ),
            "owner": ToolParameterSchema(
                type="string",
                description="Optional owner name or email filter (partial match)",
            ),
            "limit": ToolParameterSchema(
                type="integer",
                description="Max batches to return (default 25, max 50)",
                default=25,
            ),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            limit = _cap_limit(params.get("limit"), 25)
            status_filter = params.get("status")
            search = params.get("search")
            owner_filter = params.get("owner")

            owner_user = aliased(User)
            stmt = (
                select(TrainingBatch, owner_user.full_name, owner_user.email)
                .outerjoin(owner_user, owner_user.id == TrainingBatch.owner_id)
                .where(TrainingBatch.is_deleted == False)
            )
            count_stmt = (
                select(func.count(TrainingBatch.id))
                .outerjoin(owner_user, owner_user.id == TrainingBatch.owner_id)
                .where(TrainingBatch.is_deleted == False)
            )

            if status_filter:
                stmt = stmt.where(func.lower(TrainingBatch.status) == status_filter.strip().lower())
                count_stmt = count_stmt.where(func.lower(TrainingBatch.status) == status_filter.strip().lower())
            if search:
                stmt = stmt.where(TrainingBatch.batch_name.ilike(f"%{search.strip()}%"))
                count_stmt = count_stmt.where(TrainingBatch.batch_name.ilike(f"%{search.strip()}%"))
            if owner_filter:
                of = f"%{owner_filter.strip()}%"
                ocond = or_(owner_user.full_name.ilike(of), owner_user.email.ilike(of))
                stmt = stmt.where(ocond)
                count_stmt = count_stmt.where(ocond)

            total_count = (await db.execute(count_stmt)).scalar() or 0
            batches = (await db.execute(stmt.order_by(TrainingBatch.id.desc()).limit(limit))).all()

            batch_ids = [b.id for b, _, _ in batches]
            alloc_map: dict[int, dict[str, int]] = {bid: {} for bid in batch_ids}
            if batch_ids:
                alloc_rows = (
                    await db.execute(
                        select(
                            TrainingCandidateAllocation.batch_id,
                            TrainingCandidateAllocation.status,
                            func.count(TrainingCandidateAllocation.id),
                        )
                        .where(
                            and_(
                                TrainingCandidateAllocation.batch_id.in_(batch_ids),
                                TrainingCandidateAllocation.is_deleted == False,
                            )
                        )
                        .group_by(TrainingCandidateAllocation.batch_id, TrainingCandidateAllocation.status)
                    )
                ).all()
                for bid, st, cnt in alloc_rows:
                    alloc_map.setdefault(bid, {})[st or "allocated"] = cnt

            items = []
            for b, oname, oemail in batches:
                st_counts = alloc_map.get(b.id, {})
                items.append(
                    {
                        "id": b.id,
                        "batch_name": b.batch_name,
                        "status": b.status,
                        "owner_id": b.owner_id,
                        "owner_name": oname,
                        "owner_email": oemail,
                        "start_date": str(b.start_date) if b.start_date else None,
                        "approx_close_date": str(b.approx_close_date) if b.approx_close_date else None,
                        "disability_types": b.disability_types,
                        "courses": b.courses,
                        "total_candidates": sum(st_counts.values()),
                        "status_breakdown": st_counts,
                        "created_at": str(b.created_at),
                        "updated_at": str(b.updated_at),
                    }
                )

            return ToolResult(
                success=True,
                message=f"Returned {len(items)} of {total_count} training batches.",
                data={"total_count": total_count, "batches": items},
            )
        except Exception as e:
            logger.exception("Error in list_training_batches")
            return ToolResult(success=False, message=str(e), error=str(e))


class GetBatchAttendanceTool(BaseTool):
    definition = ToolDefinition(
        name="get_batch_attendance",
        description=(
            "Get attendance statistics for a specific training batch or across batches, "
            "including overall attendance rate and candidates below a threshold (default 75%)."
        ),
        category="training",
        is_read_only=True,
        parameters={
            "batch_id": ToolParameterSchema(type="integer", description="Training batch ID"),
            "batch_name": ToolParameterSchema(type="string", description="Training batch name (partial match)"),
            "min_attendance_pct": ToolParameterSchema(
                type="number",
                description="Threshold percentage to flag low-attendance candidates (default 75.0)",
                default=75.0,
            ),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            batch_id = params.get("batch_id")
            batch_name = params.get("batch_name")
            threshold = float(params.get("min_attendance_pct") or 75.0)

            b_stmt = select(TrainingBatch).where(TrainingBatch.is_deleted == False)
            if batch_id is not None:
                b_stmt = b_stmt.where(TrainingBatch.id == int(batch_id))
            elif batch_name:
                b_stmt = b_stmt.where(TrainingBatch.batch_name.ilike(f"%{batch_name.strip()}%"))

            batches = (await db.execute(b_stmt.order_by(TrainingBatch.id.desc()).limit(20))).scalars().all()
            if not batches:
                return ToolResult(success=True, message="No matching training batches found.", data={"batches": []})

            batch_summaries = []
            low_attendance_candidates = []

            for b in batches:
                att_rows = (
                    await db.execute(
                        select(
                            TrainingAttendance.candidate_id,
                            Candidate.name,
                            Candidate.email,
                            TrainingAttendance.status,
                            func.count(TrainingAttendance.id),
                        )
                        .join(Candidate, Candidate.id == TrainingAttendance.candidate_id)
                        .where(
                            and_(
                                TrainingAttendance.batch_id == b.id,
                                TrainingAttendance.is_deleted == False,
                            )
                        )
                        .group_by(
                            TrainingAttendance.candidate_id,
                            Candidate.name,
                            Candidate.email,
                            TrainingAttendance.status,
                        )
                    )
                ).all()

                cand_stats: dict[int, dict[str, Any]] = {}
                batch_present = 0
                batch_total = 0

                for cid, cname, cemail, st, cnt in att_rows:
                    entry = cand_stats.setdefault(
                        cid,
                        {"candidate_id": cid, "name": cname, "email": cemail, "present": 0, "total": 0},
                    )
                    entry["total"] += cnt
                    batch_total += cnt
                    if (st or "").lower() in ("present", "late", "half_day"):
                        weight = 0.5 if (st or "").lower() == "half_day" else 1.0
                        entry["present"] += cnt * weight
                        batch_present += cnt * weight

                below_count = 0
                for cid, cs in cand_stats.items():
                    pct = round((cs["present"] / cs["total"]) * 100.0, 1) if cs["total"] > 0 else 0.0
                    if pct < threshold:
                        below_count += 1
                        if len(low_attendance_candidates) < MAX_ROWS:
                            low_attendance_candidates.append(
                                {
                                    "batch_id": b.id,
                                    "batch_name": b.batch_name,
                                    "candidate_id": cid,
                                    "candidate_name": cs["name"],
                                    "email": cs["email"],
                                    "attendance_pct": pct,
                                    "sessions_attended": cs["present"],
                                    "total_sessions": cs["total"],
                                }
                            )

                overall_pct = round((batch_present / batch_total) * 100.0, 1) if batch_total > 0 else None
                batch_summaries.append(
                    {
                        "batch_id": b.id,
                        "batch_name": b.batch_name,
                        "status": b.status,
                        "overall_attendance_pct": overall_pct,
                        "tracked_candidates": len(cand_stats),
                        "candidates_below_threshold": below_count,
                    }
                )

            return ToolResult(
                success=True,
                message=(
                    f"Computed attendance for {len(batch_summaries)} batch(es); "
                    f"{len(low_attendance_candidates)} candidate(s) below {threshold}%."
                ),
                data={
                    "threshold_pct": threshold,
                    "batches": batch_summaries,
                    "low_attendance_candidates": low_attendance_candidates,
                },
            )
        except Exception as e:
            logger.exception("Error in get_batch_attendance")
            return ToolResult(success=False, message=str(e), error=str(e))


class GetMockInterviewResultsTool(BaseTool):
    definition = ToolDefinition(
        name="get_mock_interview_results",
        description="Get training mock interview statistics and candidate evaluations by batch or status.",
        category="training",
        is_read_only=True,
        parameters={
            "batch_id": ToolParameterSchema(type="integer", description="Optional batch ID"),
            "status": ToolParameterSchema(
                type="string",
                description="Optional status filter (pending, cleared, re-test, rejected, absent)",
            ),
            "interviewer": ToolParameterSchema(
                type="string",
                description="Optional interviewer name or email filter (partial match)",
            ),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 25, max 50)", default=25),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            limit = _cap_limit(params.get("limit"), 25)
            batch_id = params.get("batch_id")
            status_filter = params.get("status")
            interviewer_filter = params.get("interviewer")

            int_user = aliased(User)
            base_cond = [TrainingMockInterview.is_deleted == False]
            if batch_id is not None:
                base_cond.append(TrainingMockInterview.batch_id == int(batch_id))
            if status_filter:
                base_cond.append(func.lower(TrainingMockInterview.status) == status_filter.strip().lower())
            if interviewer_filter:
                iv = f"%{interviewer_filter.strip()}%"
                base_cond.append(
                    or_(
                        TrainingMockInterview.interviewer_name.ilike(iv),
                        int_user.full_name.ilike(iv),
                        int_user.email.ilike(iv),
                    )
                )

            agg_rows = (
                await db.execute(
                    select(
                        TrainingMockInterview.status,
                        func.count(TrainingMockInterview.id),
                        func.avg(TrainingMockInterview.overall_rating),
                    )
                    .outerjoin(int_user, int_user.id == TrainingMockInterview.interviewer_id)
                    .where(and_(*base_cond))
                    .group_by(TrainingMockInterview.status)
                )
            ).all()

            status_summary = {
                (r[0] or "pending"): {
                    "count": r[1],
                    "avg_rating": round(float(r[2]), 2) if r[2] is not None else None,
                }
                for r in agg_rows
            }

            rows = (
                await db.execute(
                    select(
                        TrainingMockInterview,
                        Candidate.name,
                        TrainingBatch.batch_name,
                        int_user.full_name,
                        int_user.email,
                    )
                    .join(Candidate, Candidate.id == TrainingMockInterview.candidate_id)
                    .join(TrainingBatch, TrainingBatch.id == TrainingMockInterview.batch_id)
                    .outerjoin(int_user, int_user.id == TrainingMockInterview.interviewer_id)
                    .where(and_(*base_cond))
                    .order_by(TrainingMockInterview.interview_date.desc())
                    .limit(limit)
                )
            ).all()

            records = [
                {
                    "id": m.id,
                    "candidate_id": m.candidate_id,
                    "candidate_name": cname,
                    "batch_id": m.batch_id,
                    "batch_name": bname,
                    "interviewer_id": m.interviewer_id,
                    "interviewer_name": m.interviewer_name or iname,
                    "interviewer_email": iemail,
                    "interview_type": m.interview_type,
                    "interview_category": m.interview_category,
                    "status": m.status,
                    "overall_rating": m.overall_rating,
                    "interview_date": str(m.interview_date),
                    "feedback": m.feedback,
                    "created_at": str(m.created_at),
                }
                for m, cname, bname, iname, iemail in rows
            ]

            total_count = sum(v["count"] for v in status_summary.values())
            return ToolResult(
                success=True,
                message=f"Found {total_count} mock interview(s).",
                data={
                    "total_count": total_count,
                    "status_summary": status_summary,
                    "interviews": records,
                },
            )
        except Exception as e:
            logger.exception("Error in get_mock_interview_results")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── 5. Placement Job Roles, Pipeline, Interviews & Offers ───────────────────

class ListJobRolesTool(BaseTool):
    definition = ToolDefinition(
        name="list_job_roles",
        description=(
            "List placement job roles with company name, status, vacancies, salary range, "
            "and mapped candidate counts."
        ),
        category="placement",
        is_read_only=True,
        parameters={
            "status": ToolParameterSchema(
                type="string",
                description="Optional status filter ('active', 'inactive', 'closed')",
            ),
            "search": ToolParameterSchema(
                type="string",
                description="Optional search term for job title or company name",
            ),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 25, max 50)", default=25),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            limit = _cap_limit(params.get("limit"), 25)
            status_filter = params.get("status")
            search = params.get("search")

            creator_user = aliased(User)
            stmt = (
                select(JobRole, Company.name, creator_user.full_name, creator_user.email)
                .join(Company, Company.id == JobRole.company_id)
                .outerjoin(creator_user, creator_user.id == JobRole.created_by_id)
                .where(JobRole.is_deleted == False)
            )
            if status_filter:
                stmt = stmt.where(JobRole.status == status_filter.strip().lower())
            if search:
                s = f"%{search.strip()}%"
                stmt = stmt.where(or_(JobRole.title.ilike(s), Company.name.ilike(s)))

            rows = (await db.execute(stmt.order_by(JobRole.id.desc()).limit(limit))).all()
            jr_ids = [jr.id for jr, _, _, _ in rows]

            stage_map: dict[int, dict[str, int]] = {}
            if jr_ids:
                pm_rows = (
                    await db.execute(
                        select(
                            PlacementMapping.job_role_id,
                            PlacementMapping.status,
                            func.count(PlacementMapping.id),
                        )
                        .where(
                            and_(
                                PlacementMapping.job_role_id.in_(jr_ids),
                                PlacementMapping.is_deleted == False,
                                PlacementMapping.is_active == True,
                            )
                        )
                        .group_by(PlacementMapping.job_role_id, PlacementMapping.status)
                    )
                ).all()
                for jid, st, cnt in pm_rows:
                    st_key = str(st.value if hasattr(st, "value") else st)
                    stage_map.setdefault(jid, {})[st_key] = cnt

            items = []
            for jr, comp_name, c_name, c_email in rows:
                stages = stage_map.get(jr.id, {})
                items.append(
                    {
                        "id": jr.id,
                        "title": jr.title,
                        "company_id": jr.company_id,
                        "company_name": comp_name,
                        "status": str(jr.status.value if hasattr(jr.status, "value") else jr.status),
                        "no_of_vacancies": jr.no_of_vacancies,
                        "close_date": str(jr.close_date) if jr.close_date else None,
                        "location": jr.location,
                        "salary_range": jr.salary_range,
                        "created_by_id": jr.created_by_id,
                        "created_by_name": c_name,
                        "created_by_email": c_email,
                        "created_at": str(jr.created_at),
                        "updated_at": str(jr.updated_at),
                        "total_mapped_candidates": sum(stages.values()),
                        "pipeline_stage_counts": stages,
                    }
                )

            return ToolResult(
                success=True,
                message=f"Found {len(items)} job role(s).",
                data={"total_count": len(items), "job_roles": items},
            )
        except Exception as e:
            logger.exception("Error in list_job_roles")
            return ToolResult(success=False, message=str(e), error=str(e))


class GetJobRolePipelineTool(BaseTool):
    definition = ToolDefinition(
        name="get_job_role_pipeline",
        description=(
            "Get the Kanban placement pipeline for a job role (by job_role_id or title): "
            "stage counts and the list of mapped candidates with current stage, match score, and days in pipeline."
        ),
        category="placement",
        is_read_only=True,
        parameters={
            "job_role_id": ToolParameterSchema(type="integer", description="Job Role ID"),
            "title": ToolParameterSchema(type="string", description="Job Role title (partial match)"),
            "stage": ToolParameterSchema(
                type="string",
                description="Optional stage filter (e.g. 'mapped', 'shortlisted', 'interview_l1', 'offer_made', 'joined')",
            ),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            jrid = params.get("job_role_id")
            title = params.get("title")
            stage_filter = params.get("stage")

            if not jrid and not title:
                return ToolResult(
                    success=False,
                    message="Provide either job_role_id or title.",
                    error="MISSING_FILTER",
                )

            jr_stmt = (
                select(JobRole, Company.name)
                .join(Company, Company.id == JobRole.company_id)
                .where(JobRole.is_deleted == False)
            )
            if jrid is not None:
                jr_stmt = jr_stmt.where(JobRole.id == int(jrid))
            elif title:
                jr_stmt = jr_stmt.where(JobRole.title.ilike(f"%{title.strip()}%"))

            jr_row = (await db.execute(jr_stmt.limit(1))).first()
            if not jr_row:
                return ToolResult(success=True, message="No matching job role found.", data={"job_role": None})

            jr, comp_name = jr_row

            mapper_user = aliased(User)
            pm_stmt = (
                select(PlacementMapping, Candidate, mapper_user.full_name, mapper_user.email)
                .join(Candidate, Candidate.id == PlacementMapping.candidate_id)
                .outerjoin(mapper_user, mapper_user.id == PlacementMapping.mapped_by_id)
                .where(
                    and_(
                        PlacementMapping.job_role_id == jr.id,
                        PlacementMapping.is_deleted == False,
                        PlacementMapping.is_active == True,
                    )
                )
            )
            if stage_filter:
                pm_stmt = pm_stmt.where(PlacementMapping.status == stage_filter.strip().lower())

            pm_rows = (await db.execute(pm_stmt.order_by(PlacementMapping.updated_at.asc()))).all()

            stage_counts: dict[str, int] = {}
            candidates_list = []
            now_utc = datetime.utcnow()

            for pm, cand, m_name, m_email in pm_rows:
                st = str(pm.status.value if hasattr(pm.status, "value") else pm.status)
                stage_counts[st] = stage_counts.get(st, 0) + 1
                ref_dt = pm.mapped_at.replace(tzinfo=None) if pm.mapped_at else now_utc
                days_in_pipeline = max(0, (now_utc - ref_dt).days)
                if len(candidates_list) < MAX_ROWS:
                    candidates_list.append(
                        {
                            "mapping_id": pm.id,
                            "candidate_id": cand.id,
                            "candidate_name": cand.name,
                            "email": cand.email,
                            "phone": cand.phone,
                            "city": cand.city,
                            "stage": st,
                            "priority": pm.priority,
                            "match_score": pm.match_score,
                            "mapped_by_id": pm.mapped_by_id,
                            "mapped_by_name": m_name,
                            "mapped_by_email": m_email,
                            "mapped_at": str(pm.mapped_at),
                            "updated_at": str(pm.updated_at),
                            "days_in_pipeline": days_in_pipeline,
                            "notes": pm.notes,
                        }
                    )

            return ToolResult(
                success=True,
                message=(
                    f"Pipeline for '{jr.title}' ({comp_name}): "
                    f"{len(pm_rows)} active candidate(s) across {len(stage_counts)} stage(s)."
                ),
                data={
                    "job_role": {
                        "id": jr.id,
                        "title": jr.title,
                        "company_name": comp_name,
                        "status": str(jr.status.value if hasattr(jr.status, "value") else jr.status),
                        "no_of_vacancies": jr.no_of_vacancies,
                    },
                    "total_active_candidates": len(pm_rows),
                    "stage_counts": stage_counts,
                    "candidates": candidates_list,
                },
            )
        except Exception as e:
            logger.exception("Error in get_job_role_pipeline")
            return ToolResult(success=False, message=str(e), error=str(e))


class GetInterviewsAndOffersTool(BaseTool):
    definition = ToolDefinition(
        name="get_interviews_and_offers",
        description=(
            "Get placement interview rounds (by result/round type) and job offers "
            "(by candidate response, joining status, and average offered CTC)."
        ),
        category="placement",
        is_read_only=True,
        parameters={
            "job_role_id": ToolParameterSchema(type="integer", description="Optional job role ID filter"),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 25, max 50)", default=25),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            limit = _cap_limit(params.get("limit"), 25)
            jrid = params.get("job_role_id")

            int_cond = [PlacementInterview.is_deleted == False]
            off_cond = [PlacementOffer.is_deleted == False]
            if jrid is not None:
                int_cond.append(PlacementInterview.job_role_id == int(jrid))
                off_cond.append(PlacementOffer.job_role_id == int(jrid))

            int_agg = (
                await db.execute(
                    select(PlacementInterview.result, func.count(PlacementInterview.id))
                    .where(and_(*int_cond))
                    .group_by(PlacementInterview.result)
                )
            ).all()
            interviews_by_result = {
                str(r[0].value if hasattr(r[0], "value") else r[0]): r[1] for r in int_agg
            }

            off_agg = (
                await db.execute(
                    select(
                        PlacementOffer.candidate_response,
                        PlacementOffer.joining_status,
                        func.count(PlacementOffer.id),
                        func.avg(PlacementOffer.offered_ctc),
                    )
                    .where(and_(*off_cond))
                    .group_by(PlacementOffer.candidate_response, PlacementOffer.joining_status)
                )
            ).all()

            offer_breakdown = [
                {
                    "candidate_response": str(r[0].value if hasattr(r[0], "value") else r[0]),
                    "joining_status": str(r[1].value if hasattr(r[1], "value") else r[1]) if r[1] else None,
                    "count": r[2],
                    "avg_ctc": round(float(r[3]), 2) if r[3] is not None else None,
                }
                for r in off_agg
            ]

            offered_by_user = aliased(User)
            recent_offers_rows = (
                await db.execute(
                    select(
                        PlacementOffer,
                        Candidate.name,
                        JobRole.title,
                        Company.name,
                        offered_by_user.full_name,
                        offered_by_user.email,
                    )
                    .join(Candidate, Candidate.id == PlacementOffer.candidate_id)
                    .join(JobRole, JobRole.id == PlacementOffer.job_role_id)
                    .join(Company, Company.id == JobRole.company_id)
                    .outerjoin(offered_by_user, offered_by_user.id == PlacementOffer.offered_by_id)
                    .where(and_(*off_cond))
                    .order_by(PlacementOffer.id.desc())
                    .limit(limit)
                )
            ).all()

            recent_offers = [
                {
                    "offer_id": o.id,
                    "candidate_id": o.candidate_id,
                    "candidate_name": cname,
                    "job_role_id": o.job_role_id,
                    "job_title": jtitle,
                    "company_name": comp_name,
                    "offered_ctc": o.offered_ctc,
                    "offered_designation": o.offered_designation,
                    "work_location": o.work_location,
                    "candidate_response": str(
                        o.candidate_response.value
                        if hasattr(o.candidate_response, "value")
                        else o.candidate_response
                    ),
                    "joining_status": (
                        str(o.joining_status.value if hasattr(o.joining_status, "value") else o.joining_status)
                        if o.joining_status
                        else None
                    ),
                    "offer_date": str(o.offer_date) if o.offer_date else None,
                    "joining_date": str(o.joining_date) if o.joining_date else None,
                    "offered_by_id": o.offered_by_id,
                    "offered_by_name": ob_name,
                    "offered_by_email": ob_email,
                    "created_at": str(o.created_at),
                }
                for o, cname, jtitle, comp_name, ob_name, ob_email in recent_offers_rows
            ]

            return ToolResult(
                success=True,
                message=(
                    f"Interviews: {sum(interviews_by_result.values())}; "
                    f"Offers: {sum(x['count'] for x in offer_breakdown)}."
                ),
                data={
                    "interviews_by_result": interviews_by_result,
                    "offer_breakdown": offer_breakdown,
                    "recent_offers": recent_offers,
                },
            )
        except Exception as e:
            logger.exception("Error in get_interviews_and_offers")
            return ToolResult(success=False, message=str(e), error=str(e))


class GetPlacementReportTool(BaseTool):
    definition = ToolDefinition(
        name="get_placement_report",
        description=(
            "Get placement report aggregated by company and pipeline stage, with optional "
            "start_date, end_date, or company_name filter."
        ),
        category="placement",
        is_read_only=True,
        parameters={
            "start_date": ToolParameterSchema(type="string", description="Optional start date (YYYY-MM-DD)"),
            "end_date": ToolParameterSchema(type="string", description="Optional end date (YYYY-MM-DD)"),
            "company_name": ToolParameterSchema(type="string", description="Optional company name filter"),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            start_dt = _parse_date(params.get("start_date"))
            end_dt = _parse_date(params.get("end_date"))
            company_name = params.get("company_name")

            stmt = (
                select(
                    Company.id,
                    Company.name,
                    PlacementMapping.status,
                    func.count(PlacementMapping.id),
                )
                .join(JobRole, JobRole.id == PlacementMapping.job_role_id)
                .join(Company, Company.id == JobRole.company_id)
                .where(and_(PlacementMapping.is_deleted == False, PlacementMapping.is_active == True))
                .group_by(Company.id, Company.name, PlacementMapping.status)
            )
            if start_dt:
                stmt = stmt.where(func.date(PlacementMapping.mapped_at) >= start_dt)
            if end_dt:
                stmt = stmt.where(func.date(PlacementMapping.mapped_at) <= end_dt)
            if company_name:
                stmt = stmt.where(Company.name.ilike(f"%{company_name.strip()}%"))

            rows = (await db.execute(stmt)).all()
            by_company: dict[int, dict[str, Any]] = {}
            global_stages: dict[str, int] = {}

            for cid, cname, st, cnt in rows:
                st_str = str(st.value if hasattr(st, "value") else st)
                global_stages[st_str] = global_stages.get(st_str, 0) + cnt
                comp_entry = by_company.setdefault(
                    cid,
                    {"company_id": cid, "company_name": cname, "total_mapped": 0, "stages": {}},
                )
                comp_entry["total_mapped"] += cnt
                comp_entry["stages"][st_str] = cnt

            company_list = sorted(by_company.values(), key=lambda x: x["total_mapped"], reverse=True)[:MAX_ROWS]

            return ToolResult(
                success=True,
                message=(
                    f"Placement report across {len(company_list)} company(ies), "
                    f"{sum(global_stages.values())} active mappings."
                ),
                data={
                    "global_stage_counts": global_stages,
                    "by_company": company_list,
                },
            )
        except Exception as e:
            logger.exception("Error in get_placement_report")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── 6. CRM Companies ────────────────────────────────────────────────────────

class ListCompaniesTool(BaseTool):
    definition = ToolDefinition(
        name="list_companies",
        description="List CRM companies with industry, size, status, and search filter.",
        category="crm",
        is_read_only=True,
        parameters={
            "search": ToolParameterSchema(type="string", description="Optional search by company name or industry"),
            "status": ToolParameterSchema(
                type="string",
                description="Optional status ('active', 'inactive', 'prospect', 'customer')",
            ),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 25, max 50)", default=25),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            limit = _cap_limit(params.get("limit"), 25)
            search = params.get("search")
            status_filter = params.get("status")

            stmt = select(Company).where(Company.is_deleted == False)
            count_stmt = select(func.count(Company.id)).where(Company.is_deleted == False)

            if status_filter:
                stmt = stmt.where(Company.status == status_filter.strip().lower())
                count_stmt = count_stmt.where(Company.status == status_filter.strip().lower())
            if search:
                s = f"%{search.strip()}%"
                cond = or_(Company.name.ilike(s), Company.industry.ilike(s))
                stmt = stmt.where(cond)
                count_stmt = count_stmt.where(cond)

            total_count = (await db.execute(count_stmt)).scalar() or 0
            companies = (await db.execute(stmt.order_by(Company.id.desc()).limit(limit))).scalars().all()

            items = [
                {
                    "id": c.id,
                    "name": c.name,
                    "industry": c.industry,
                    "company_size": str(c.company_size.value if hasattr(c.company_size, "value") else c.company_size)
                    if c.company_size
                    else None,
                    "status": str(c.status.value if hasattr(c.status, "value") else c.status),
                    "website": c.website,
                    "email": c.email,
                    "phone": c.phone,
                }
                for c in companies
            ]

            return ToolResult(
                success=True,
                message=f"Returned {len(items)} of {total_count} companies.",
                data={"total_count": total_count, "companies": items},
            )
        except Exception as e:
            logger.exception("Error in list_companies")
            return ToolResult(success=False, message=str(e), error=str(e))


class GetCompanyOverviewTool(BaseTool):
    definition = ToolDefinition(
        name="get_company_overview",
        description="Get full overview of a company (contacts, leads, deals, job roles, and placement stats).",
        category="crm",
        is_read_only=True,
        parameters={
            "company_id": ToolParameterSchema(type="integer", description="Company ID"),
            "company_name": ToolParameterSchema(type="string", description="Company name (partial match)"),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            cid = params.get("company_id")
            cname = params.get("company_name")
            if not cid and not cname:
                return ToolResult(
                    success=False,
                    message="Provide either company_id or company_name.",
                    error="MISSING_FILTER",
                )

            stmt = select(Company).where(Company.is_deleted == False)
            if cid is not None:
                stmt = stmt.where(Company.id == int(cid))
            elif cname:
                stmt = stmt.where(Company.name.ilike(f"%{cname.strip()}%"))

            comp = (await db.execute(stmt.limit(1))).scalar_one_or_none()
            if not comp:
                return ToolResult(success=True, message="Company not found.", data={"company": None})

            contacts = (
                await db.execute(
                    select(Contact)
                    .where(and_(Contact.company_id == comp.id, Contact.is_deleted == False))
                    .limit(20)
                )
            ).scalars().all()

            leads = (
                await db.execute(
                    select(Lead).where(and_(Lead.company_id == comp.id, Lead.is_deleted == False)).limit(20)
                )
            ).scalars().all()

            deals = (
                await db.execute(
                    select(Deal).where(and_(Deal.company_id == comp.id, Deal.is_deleted == False)).limit(20)
                )
            ).scalars().all()

            job_roles = (
                await db.execute(
                    select(JobRole).where(and_(JobRole.company_id == comp.id, JobRole.is_deleted == False)).limit(20)
                )
            ).scalars().all()

            return ToolResult(
                success=True,
                message=f"Overview for '{comp.name}': {len(contacts)} contacts, {len(job_roles)} job roles, {len(deals)} deals.",
                data={
                    "company": {
                        "id": comp.id,
                        "name": comp.name,
                        "industry": comp.industry,
                        "status": str(comp.status.value if hasattr(comp.status, "value") else comp.status),
                        "website": comp.website,
                        "address": comp.address,
                    },
                    "contacts": [
                        {"id": c.id, "name": f"{c.first_name} {c.last_name}".strip(), "email": c.email, "mobile": c.mobile}
                        for c in contacts
                    ],
                    "leads": [
                        {
                            "id": l.id,
                            "title": l.title,
                            "status": str(l.lead_status.value if hasattr(l.lead_status, "value") else l.lead_status),
                        }
                        for l in leads
                    ],
                    "deals": [
                        {
                            "id": d.id,
                            "title": d.title,
                            "stage": str(d.deal_stage.value if hasattr(d.deal_stage, "value") else d.deal_stage),
                            "value": float(d.deal_value) if d.deal_value else 0.0,
                        }
                        for d in deals
                    ],
                    "job_roles": [
                        {
                            "id": jr.id,
                            "title": jr.title,
                            "status": str(jr.status.value if hasattr(jr.status, "value") else jr.status),
                            "vacancies": jr.no_of_vacancies,
                        }
                        for jr in job_roles
                    ],
                },
            )
        except Exception as e:
            logger.exception("Error in get_company_overview")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── 7. Operations: Leave Summary & Tickets ──────────────────────────────────

class GetLeaveSummaryTool(BaseTool):
    definition = ToolDefinition(
        name="get_leave_summary",
        description="Get staff leave application counts and recent leave requests by status.",
        category="hr",
        is_read_only=True,
        parameters={
            "status": ToolParameterSchema(
                type="string",
                description="Optional status filter ('pending', 'approved', 'rejected', 'cancelled')",
            ),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 25, max 50)", default=25),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            limit = _cap_limit(params.get("limit"), 25)
            status_filter = params.get("status")

            agg_rows = (
                await db.execute(
                    select(DSRLeaveApplication.status, func.count(DSRLeaveApplication.id))
                    .where(DSRLeaveApplication.is_deleted == False)
                    .group_by(DSRLeaveApplication.status)
                )
            ).all()
            status_counts = {
                str(r[0].value if hasattr(r[0], "value") else r[0]): r[1] for r in agg_rows
            }

            stmt = (
                select(DSRLeaveApplication, User.full_name, User.email)
                .join(User, User.id == DSRLeaveApplication.user_id)
                .where(DSRLeaveApplication.is_deleted == False)
            )
            if status_filter:
                stmt = stmt.where(DSRLeaveApplication.status == status_filter.strip().lower())

            rows = (await db.execute(stmt.order_by(DSRLeaveApplication.start_date.desc()).limit(limit))).all()
            items = [
                {
                    "id": lv.id,
                    "user_name": uname,
                    "user_email": uemail,
                    "leave_type": lv.leave_type,
                    "start_date": str(lv.start_date),
                    "end_date": str(lv.end_date),
                    "status": str(lv.status.value if hasattr(lv.status, "value") else lv.status),
                    "reason": lv.reason,
                }
                for lv, uname, uemail in rows
            ]

            return ToolResult(
                success=True,
                message=f"Leave applications: {sum(status_counts.values())} total.",
                data={
                    "total_count": sum(status_counts.values()),
                    "status_counts": status_counts,
                    "leaves": items,
                },
            )
        except Exception as e:
            logger.exception("Error in get_leave_summary")
            return ToolResult(success=False, message=str(e), error=str(e))


class ListTicketsTool(BaseTool):
    definition = ToolDefinition(
        name="list_tickets",
        description="List support/system tickets and summary counts by status and priority.",
        category="hr",
        is_read_only=True,
        parameters={
            "status": ToolParameterSchema(
                type="string",
                description="Optional status ('open', 'in_progress', 'resolved', 'closed')",
            ),
            "priority": ToolParameterSchema(
                type="string",
                description="Optional priority ('low', 'medium', 'high', 'urgent')",
            ),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 25, max 50)", default=25),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            limit = _cap_limit(params.get("limit"), 25)
            status_filter = params.get("status")
            priority_filter = params.get("priority")

            agg_rows = (
                await db.execute(
                    select(Ticket.status, func.count(Ticket.id))
                    .where(Ticket.is_deleted == False)
                    .group_by(Ticket.status)
                )
            ).all()
            status_counts = {
                str(r[0].value if hasattr(r[0], "value") else r[0]): r[1] for r in agg_rows
            }

            stmt = (
                select(Ticket, User.full_name, User.email)
                .join(User, User.id == Ticket.user_id)
                .where(Ticket.is_deleted == False)
            )
            if status_filter:
                stmt = stmt.where(Ticket.status == status_filter.strip().lower())
            if priority_filter:
                stmt = stmt.where(Ticket.priority == priority_filter.strip().lower())

            rows = (await db.execute(stmt.order_by(Ticket.id.desc()).limit(limit))).all()
            items = [
                {
                    "id": t.id,
                    "ticket_number": t.ticket_number,
                    "title": t.title,
                    "status": str(t.status.value if hasattr(t.status, "value") else t.status),
                    "priority": str(t.priority.value if hasattr(t.priority, "value") else t.priority),
                    "category": str(t.category.value if hasattr(t.category, "value") else t.category),
                    "created_by": uname,
                    "created_by_email": uemail,
                    "created_at": str(t.created_at),
                }
                for t, uname, uemail in rows
            ]

            return ToolResult(
                success=True,
                message=f"Tickets: {sum(status_counts.values())} total.",
                data={
                    "total_count": sum(status_counts.values()),
                    "status_counts": status_counts,
                    "tickets": items,
                },
            )
        except Exception as e:
            logger.exception("Error in list_tickets")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Registration ─────────────────────────────────────────────────────────────

registry.register(GetMISDashboardTool())
registry.register(GetCandidateProfileTool())
registry.register(GetScreeningFunnelTool())
registry.register(ListTrainingBatchesTool())
registry.register(GetBatchAttendanceTool())
registry.register(GetMockInterviewResultsTool())
registry.register(ListJobRolesTool())
registry.register(GetJobRolePipelineTool())
registry.register(GetInterviewsAndOffersTool())
registry.register(GetPlacementReportTool())
registry.register(ListCompaniesTool())
registry.register(GetCompanyOverviewTool())
registry.register(GetLeaveSummaryTool())
registry.register(ListTicketsTool())

