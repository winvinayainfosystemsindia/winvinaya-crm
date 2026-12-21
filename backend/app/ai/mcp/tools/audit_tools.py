"""
AI Engine & MCP — Universal Cross-Module Data Quality & Staff Attribution Audit Tools
=====================================================================================

Strictly read-only tools enabling administrators and managers to:
1. Resolve staff names/emails/roles (`list_staff_users`)
2. Run full-dataset data quality & completeness audits grouped by staff member across
   ANY MIS module (`audit_module_data`)
3. Inspect full record-level data with staff attribution and filters (`list_module_records`)
4. Inspect system (`activity_logs`) and CRM (`crm_activity_logs`) edit trails with
   before/after field diffs (`get_activity_audit_logs`)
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
from app.models.activity_log import ActivityLog
from app.models.candidate import Candidate
from app.models.candidate_assignment import CandidateAssignment
from app.models.candidate_counseling import CandidateCounseling
from app.models.candidate_document import CandidateDocument
from app.models.candidate_screening import CandidateScreening
from app.models.company import Company
from app.models.crm_activity_log import CRMActivityLog
from app.models.crm_task import CRMTask
from app.models.deal import Deal
from app.models.dsr_activity import DSRActivity, activity_assignments
from app.models.dsr_entry import DSREntry
from app.models.dsr_project import DSRProject
from app.models.dynamic_field import DynamicField
from app.models.job_role import JobRole
from app.models.lead import Lead
from app.models.placement_interview import PlacementInterview
from app.models.placement_mapping import PlacementMapping
from app.models.placement_offer import PlacementOffer
from app.models.ticket import Ticket
from app.models.training_assignment import TrainingAssignment
from app.models.training_attendance import TrainingAttendance
from app.models.training_batch import TrainingBatch
from app.models.training_batch_plan import TrainingBatchPlan
from app.models.training_candidate_allocation import TrainingCandidateAllocation
from app.models.training_candidate_analysis import TrainingCandidateAnalysis
from app.models.training_mock_interview import TrainingMockInterview
from app.models.user import User, UserRole

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_ROWS = 50
MAX_AUDIT_SCAN = 25000

VALID_SCREENING_REJECTED_REASONS = {
    "no response",
    "not interested",
    "domain specific",
    "studying",
    "working",
}

VALID_SCREENING_IN_PROGRESS_REASONS = {
    "follow-up required",
    "assessment sent",
    "assessment completed",
}

DEFAULT_TEXT_FIELD_BY_MODULE: dict[str, str] = {
    "screening": "others.comments",
    "counseling": "feedback",
    "mock_interviews": "feedback",
    "placement_interviews": "feedback",
    "placement_mappings": "notes",
    "training_allocations": "dropout_remark",
    "crm_leads": "lost_reason",
    "crm_deals": "lost_reason",
}

EMPTY_SENTINELS = {"__empty__", "__missing__", "__null__"}
NON_EMPTY_SENTINELS = {"__non_empty__", "__present__"}

AUDITABLE_MODULES = [
    "screening",
    "unscreened_candidates",
    "counseling",
    "candidates",
    "documents",
    "training_batches",
    "training_allocations",
    "attendance",
    "training_assignments",
    "mock_interviews",
    "candidate_analysis",
    "job_roles",
    "placement_mappings",
    "placement_interviews",
    "placement_offers",
    "dsr_entries",
    "dsr_activities",
    "crm_leads",
    "crm_deals",
    "crm_tasks",
    "tickets",
]

MODULE_ATTRIBUTION_META: dict[str, str] = {
    "screening": "candidate_screenings.screened_by_id -> users.id",
    "unscreened_candidates": "candidate_assignments.user_id -> users.id (sourcing owner; NULL = no staff assigned)",
    "counseling": "candidate_counseling.counselor_id -> users.id (fallback: counselor_name)",
    "candidates": "candidate_assignments.user_id -> users.id (sourcing owner)",
    "documents": "candidate_documents.uploaded_by_id -> users.id",
    "training_batches": "training_batches.owner_id -> users.id",
    "training_allocations": "training_batches.owner_id -> users.id (batch owner)",
    "attendance": "training_batch_plans.trainer_user_id -> users.id (fallback: trainer / batch owner)",
    "training_assignments": "training_assignments.trainer_id -> users.id",
    "mock_interviews": "training_mock_interviews.interviewer_id -> users.id (fallback: interviewer_name)",
    "candidate_analysis": "training_candidate_analysis.analyst_name (free-text) / batch owner",
    "job_roles": "job_roles.created_by_id -> users.id",
    "placement_mappings": "placement_mappings.mapped_by_id -> users.id",
    "placement_interviews": "placement_interviews.interviewer_id / scheduled_by_id -> users.id",
    "placement_offers": "placement_offers.offered_by_id -> users.id",
    "dsr_entries": "dsr_entries.user_id -> users.id",
    "dsr_activities": "dsr_activities.assigned_to / dsr_activity_assignments / project.owner_id -> users.id",
    "crm_leads": "leads.assigned_to -> users.id",
    "crm_deals": "deals.assigned_to -> users.id",
    "crm_tasks": "crm_tasks.assigned_to -> users.id (also created_by)",
    "tickets": "tickets.user_id -> users.id",
}

PLACEHOLDER_VALUES = {
    "na", "n/a", "nil", "none", "null", "-", "--", "---", ".", "..",
    "test", "testing", "asdf", "xxx", "tbd",
}


# ── Helpers ──────────────────────────────────────────────────────────────────

def _is_privileged(user: "User") -> bool:
    return bool(user.is_superuser or user.role in (UserRole.ADMIN, UserRole.MANAGER))


def _enum_str(val: Any) -> str | None:
    if val is None:
        return None
    return str(val.value if hasattr(val, "value") else val)


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    return str(val)


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _cap_limit(raw_limit: Any, default: int = 25) -> int:
    try:
        val = int(raw_limit) if raw_limit is not None else default
    except (TypeError, ValueError):
        val = default
    return max(1, min(val, MAX_ROWS))


def _cap_offset(raw_offset: Any) -> int:
    try:
        val = int(raw_offset) if raw_offset is not None else 0
    except (TypeError, ValueError):
        val = 0
    return max(0, val)


def _parse_date(val: Any) -> date | None:
    if not val:
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    return date.fromisoformat(str(val).strip()[:10])


def _parse_staff_terms(staff_name: Any) -> list[str]:
    if not staff_name:
        return []
    return [t.strip() for t in str(staff_name).split(",") if t.strip()]


def _parse_csv_lower(val: Any) -> list[str]:
    if not val:
        return []
    return [t.strip().lower() for t in str(val).split(",") if t.strip()]


def _apply_status_filter(conds: list[Any], col: Any, status_values: list[str], *, coalesce_empty: bool = False) -> None:
    if not status_values:
        return
    expr = func.lower(func.coalesce(col, "")) if coalesce_empty else func.lower(col)
    if len(status_values) == 1:
        conds.append(expr == status_values[0])
    else:
        conds.append(expr.in_(status_values))


def _extract_dot_path(record: dict[str, Any], path: str) -> Any:
    if not isinstance(record, dict) or not path:
        return None
    cur: Any = record
    for part in path.strip().split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur.get(part)
        else:
            return None
    return cur


def _normalize_group_value(val: Any) -> tuple[str, bool]:
    if _is_empty(val):
        return "(Blank / Missing)", True
    if isinstance(val, bool):
        return ("Yes" if val else "No"), False
    if isinstance(val, list):
        parts = [str(x).strip() for x in val if not _is_empty(x)]
        if not parts:
            return "(Blank / Missing)", True
        return ", ".join(parts), False
    return str(val).strip(), False


def _matches_field_filter(record: dict[str, Any], path: str | None, expected: str | None) -> bool:
    if not path:
        return True
    val = _extract_dot_path(record, path)
    if expected is None:
        return not _is_empty(val)
    exp_raw = str(expected).strip()
    exp_low = exp_raw.lower()
    if exp_low in EMPTY_SENTINELS:
        return _is_empty(val)
    if exp_low in NON_EMPTY_SENTINELS:
        return not _is_empty(val)
    label, is_missing = _normalize_group_value(val)
    if is_missing:
        return False
    label_low = label.lower()
    if exp_raw.startswith("~"):
        needle = exp_raw[1:].strip().lower()
        return needle in label_low
    targets = [t.strip().lower() for t in exp_raw.split(",") if t.strip()]
    return label_low in targets


def _discover_json_keys(records: list[dict[str, Any]]) -> dict[str, list[str]]:
    key_sets: dict[str, set[str]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for k, v in rec.items():
            if isinstance(v, dict) and v:
                key_sets.setdefault(k, set()).update(str(subk) for subk in v.keys())
    return {k: sorted(vs) for k, vs in sorted(key_sets.items())}


def _staff_filter_clause(
    terms: list[str],
    *,
    user_alias: Any = None,
    free_text_cols: tuple[Any, ...] = (),
) -> Any | None:
    if not terms:
        return None
    per_term = []
    for term in terms:
        pat = f"%{term}%"
        sub = []
        if user_alias is not None:
            sub.extend([
                user_alias.full_name.ilike(pat),
                user_alias.username.ilike(pat),
                user_alias.email.ilike(pat),
            ])
        for col in free_text_cols:
            sub.append(col.ilike(pat))
        if sub:
            per_term.append(or_(*sub))
    return or_(*per_term) if per_term else None


def _is_empty(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return False
    if isinstance(val, str):
        return val.strip() == ""
    if isinstance(val, list):
        return len(val) == 0 or all(_is_empty(v) for v in val)
    if isinstance(val, dict):
        return len(val) == 0 or all(_is_empty(v) for v in val.values())
    return False


def _is_placeholder(val: Any) -> bool:
    if isinstance(val, str):
        cleaned = val.strip().lower()
        return cleaned != "" and cleaned in PLACEHOLDER_VALUES
    return False


def _check_field_value(
    issues: list[str],
    field_name: str,
    val: Any,
    *,
    missing_prefix: str = "missing_",
    check_placeholder: bool = True,
) -> None:
    if _is_empty(val):
        issues.append(f"{missing_prefix}{field_name}")
    elif check_placeholder and _is_placeholder(val):
        issues.append(f"placeholder_value:{field_name}")


def _staff_identity(
    staff_id: int | None,
    user_full_name: str | None,
    user_email: str | None,
    user_role: Any = None,
    fallback_name: str | None = None,
) -> dict[str, Any]:
    display_name = user_full_name or fallback_name
    if not display_name:
        display_name = "Unattributed (NULL)" if staff_id is None else f"User #{staff_id}"
    return {
        "staff_id": staff_id,
        "staff_name": display_name,
        "staff_email": user_email,
        "staff_role": _enum_str(user_role),
    }


def _apply_date_bounds(conds: list[Any], col: Any, start_dt: date | None, end_dt: date | None) -> None:
    if start_dt:
        conds.append(func.date(col) >= start_dt)
    if end_dt:
        conds.append(func.date(col) <= end_dt)


def _check_dynamic_fields(
    issues: list[str],
    others: Any,
    required_dyn_fields: list[DynamicField],
) -> None:
    if not required_dyn_fields:
        return
    data = others if isinstance(others, dict) else {}
    for df in required_dyn_fields:
        val = data.get(df.name)
        if _is_empty(val):
            issues.append(f"missing_required_field:{df.name}")
        elif _is_placeholder(val):
            issues.append(f"placeholder_value:{df.name}")


def _is_candidate_disabled(disability_details: Any) -> bool:
    if not isinstance(disability_details, dict):
        return False
    is_dis = str(disability_details.get("is_disabled", "")).strip().lower()
    if is_dis == "true":
        return True
    if not _is_empty(disability_details.get("disability_type")):
        return True
    if not _is_empty(disability_details.get("type")):
        return True
    return False


async def _load_dynamic_fields(
    db: "AsyncSession", entity_type: str
) -> tuple[list[DynamicField], list[DynamicField]]:
    rows = (
        await db.execute(
            select(DynamicField)
            .where(
                and_(
                    DynamicField.entity_type == entity_type,
                    DynamicField.is_deleted == False,
                )
            )
            .order_by(DynamicField.order.asc(), DynamicField.id.asc())
        )
    ).scalars().all()
    required = [df for df in rows if df.is_required]
    optional = [df for df in rows if not df.is_required]
    return required, optional


async def _load_required_dynamic_fields(db: "AsyncSession", entity_type: str) -> list[DynamicField]:
    required, _ = await _load_dynamic_fields(db, entity_type)
    return required


def evaluate_screening_record(
    scr: CandidateScreening,
    candidate_disability_details: Any,
    uploaded_doc_types: set[str],
    required_dyn_fields: list[DynamicField],
    optional_dyn_fields: list[DynamicField] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """
    Evaluate a single CandidateScreening record against all real Screening form fields.
    Returns (issues, field_checks) where field_checks[key] is one of:
      'filled' | 'missing' | 'placeholder' | 'invalid' | 'not_applicable'
    """
    issues: list[str] = []
    field_checks: dict[str, str] = {}

    if scr.screened_by_id is None:
        issues.append("missing_screened_by")
        field_checks["screened_by"] = "missing"
    else:
        field_checks["screened_by"] = "filled"

    if _is_empty(scr.status):
        issues.append("missing_status")
        field_checks["status"] = "missing"
    elif _is_placeholder(scr.status):
        issues.append("placeholder_value:status")
        field_checks["status"] = "placeholder"
    else:
        field_checks["status"] = "filled"

    others_dict = scr.others if isinstance(scr.others, dict) else {}
    reason = others_dict.get("reason")
    comments = others_dict.get("comments")
    st_norm = (scr.status or "").strip().lower()

    if st_norm == "rejected":
        _check_field_value(issues, "reason", reason)
        field_checks["reason"] = (
            "missing" if _is_empty(reason) else ("placeholder" if _is_placeholder(reason) else "filled")
        )
        if not _is_empty(reason) and str(reason).strip().lower() in VALID_SCREENING_IN_PROGRESS_REASONS:
            issues.append("mismatched_reason_for_rejected_status")
            field_checks["reason"] = "invalid"
        _check_field_value(issues, "comments", comments)
        field_checks["comments"] = (
            "missing" if _is_empty(comments) else ("placeholder" if _is_placeholder(comments) else "filled")
        )
        return issues, field_checks

    if st_norm in ("in progress", "in_progress"):
        _check_field_value(issues, "reason", reason)
        field_checks["reason"] = (
            "missing" if _is_empty(reason) else ("placeholder" if _is_placeholder(reason) else "filled")
        )
        if not _is_empty(reason) and str(reason).strip().lower() in VALID_SCREENING_REJECTED_REASONS:
            issues.append("mismatched_reason_for_in_progress_status")
            field_checks["reason"] = "invalid"
        _check_field_value(issues, "comments", comments)
        field_checks["comments"] = (
            "missing" if _is_empty(comments) else ("placeholder" if _is_placeholder(comments) else "filled")
        )
        return issues, field_checks

    # Completed / Selected / Pending / blank — full Screening form completeness audit
    # 1. Consent
    c_status = (scr.consent_status or "").strip().lower()
    if _is_empty(scr.consent_status):
        issues.append("missing_consent_status")
        field_checks["consent_status"] = "missing"
    elif _is_placeholder(scr.consent_status):
        issues.append("placeholder_value:consent_status")
        field_checks["consent_status"] = "placeholder"
    elif c_status == "pending":
        issues.append("consent_pending_not_accepted")
        field_checks["consent_status"] = "invalid"
    elif c_status in ("agreed", "accepted", "given", "yes"):
        if scr.consent_at is None:
            issues.append("consent_missing_timestamp")
            field_checks["consent_status"] = "invalid"
        else:
            field_checks["consent_status"] = "filled"
    else:
        field_checks["consent_status"] = "filled"

    # 2. Skills (JSON)
    skills = scr.skills
    if _is_empty(skills):
        issues.append("missing_skills")
        field_checks["skills"] = "missing"
    else:
        field_checks["skills"] = "filled"
        if isinstance(skills, dict) and ("technical_skills" in skills or "soft_skills" in skills):
            tech = skills.get("technical_skills")
            soft = skills.get("soft_skills")
            if _is_empty(tech):
                issues.append("missing_technical_skills")
                field_checks["technical_skills"] = "missing"
            else:
                field_checks["technical_skills"] = "filled"
            if _is_empty(soft):
                issues.append("missing_soft_skills")
                field_checks["soft_skills"] = "missing"
            else:
                field_checks["soft_skills"] = "filled"

    # 3. Previous Training (JSON)
    prev_tr = scr.previous_training
    if _is_empty(prev_tr):
        issues.append("missing_previous_training")
        field_checks["previous_training"] = "missing"
    else:
        field_checks["previous_training"] = "filled"
        if isinstance(prev_tr, dict):
            if prev_tr.get("attended_any_training"):
                td = prev_tr.get("training_details")
                if _is_empty(td) or _is_placeholder(td):
                    issues.append("missing_previous_training_details")
                    field_checks["previous_training_details"] = "missing" if _is_empty(td) else "placeholder"
                else:
                    field_checks["previous_training_details"] = "filled"
            if prev_tr.get("is_winvinaya_student"):
                wy = prev_tr.get("winvinaya_year")
                wb = prev_tr.get("winvinaya_batch")
                if _is_empty(wy) or _is_empty(wb):
                    issues.append("missing_winvinaya_student_details")
                    field_checks["winvinaya_student_details"] = "missing"
                else:
                    field_checks["winvinaya_student_details"] = "filled"

    # 4. Logistics, Discovery & Comments (others JSON)
    source_of_info = others_dict.get("source_of_info")
    if _is_empty(source_of_info):
        issues.append("missing_source_of_info")
        field_checks["source_of_info"] = "missing"
    elif _is_placeholder(source_of_info):
        issues.append("placeholder_value:source_of_info")
        field_checks["source_of_info"] = "placeholder"
    else:
        field_checks["source_of_info"] = "filled"

    family_income = others_dict.get("family_annual_income")
    if _is_empty(family_income):
        issues.append("missing_family_annual_income")
        field_checks["family_annual_income"] = "missing"
    elif _is_placeholder(family_income):
        issues.append("placeholder_value:family_annual_income")
        field_checks["family_annual_income"] = "placeholder"
    else:
        field_checks["family_annual_income"] = "filled"

    if _is_empty(comments):
        issues.append("missing_comments")
        field_checks["comments"] = "missing"
    elif _is_placeholder(comments):
        issues.append("placeholder_value:comments")
        field_checks["comments"] = "placeholder"
    else:
        field_checks["comments"] = "filled"

    if "ready_to_relocate_bangalore" not in others_dict or others_dict.get("ready_to_relocate_bangalore") is None:
        issues.append("missing_ready_to_relocate_bangalore")
        field_checks["ready_to_relocate_bangalore"] = "missing"
    else:
        field_checks["ready_to_relocate_bangalore"] = "filled"

    # 5. Family Details (JSON list)
    fam = scr.family_details
    if _is_empty(fam):
        issues.append("missing_family_details")
        field_checks["family_details"] = "missing"
    else:
        field_checks["family_details"] = "filled"
        if isinstance(fam, list):
            dict_members = [m for m in fam if isinstance(m, dict)]
            if dict_members:
                miss_name = False
                miss_rel = False
                bad_phone = False
                miss_occ = False
                for m in dict_members:
                    if _is_empty(m.get("name")) or _is_placeholder(m.get("name")):
                        miss_name = True
                    if _is_empty(m.get("relation")):
                        miss_rel = True
                    raw_phone = str(m.get("phone") or "").strip()
                    digits = "".join(ch for ch in raw_phone if ch.isdigit())
                    if not digits or len(digits) != 10:
                        bad_phone = True
                    if _is_empty(m.get("occupation")) or _is_placeholder(m.get("occupation")):
                        miss_occ = True
                if miss_name:
                    issues.append("family_member_missing_name")
                    field_checks["family_member_name"] = "missing"
                else:
                    field_checks["family_member_name"] = "filled"
                if miss_rel:
                    issues.append("family_member_missing_relation")
                    field_checks["family_member_relation"] = "missing"
                else:
                    field_checks["family_member_relation"] = "filled"
                if bad_phone:
                    issues.append("family_member_missing_or_invalid_phone")
                    field_checks["family_member_phone"] = "invalid"
                else:
                    field_checks["family_member_phone"] = "filled"
                if miss_occ:
                    issues.append("family_member_missing_occupation")
                    field_checks["family_member_occupation"] = "missing"
                else:
                    field_checks["family_member_occupation"] = "filled"

    # 6. Documents (documents_upload JSON OR active CandidateDocument records)
    docs = scr.documents_upload if isinstance(scr.documents_upload, dict) else {}
    has_resume = bool(docs.get("resume")) or ("resume" in uploaded_doc_types)
    has_degree = (
        bool(docs.get("degree_qualification"))
        or ("degree_certificate" in uploaded_doc_types)
        or ("degree_qualification" in uploaded_doc_types)
    )
    if has_resume:
        field_checks["doc_resume"] = "filled"
    else:
        issues.append("doc_missing_resume")
        field_checks["doc_resume"] = "missing"

    if has_degree:
        field_checks["doc_degree_qualification"] = "filled"
    else:
        issues.append("doc_missing_degree_qualification")
        field_checks["doc_degree_qualification"] = "missing"

    if _is_candidate_disabled(candidate_disability_details):
        has_dis_cert = bool(docs.get("disability_certificate")) or ("disability_certificate" in uploaded_doc_types)
        if has_dis_cert:
            field_checks["doc_disability_certificate"] = "filled"
        else:
            issues.append("doc_missing_disability_certificate")
            field_checks["doc_disability_certificate"] = "missing"
    else:
        field_checks["doc_disability_certificate"] = "not_applicable"

    # 7. Dynamic Fields
    for df in required_dyn_fields:
        val = others_dict.get(df.name)
        key = f"dynamic:{df.name}"
        if _is_empty(val):
            issues.append(f"missing_required_field:{df.name}")
            field_checks[key] = "missing"
        elif _is_placeholder(val):
            issues.append(f"placeholder_value:{df.name}")
            field_checks[key] = "placeholder"
        else:
            field_checks[key] = "filled"

    for df in (optional_dyn_fields or []):
        val = others_dict.get(df.name)
        key = f"dynamic:{df.name}"
        if _is_empty(val):
            field_checks[key] = "missing"
        elif _is_placeholder(val):
            issues.append(f"placeholder_value:{df.name}")
            field_checks[key] = "placeholder"
        else:
            field_checks[key] = "filled"

    return issues, field_checks


def summarize_screening_field_completeness(
    field_checks_list: list[dict[str, str]],
) -> dict[str, dict[str, Any]]:
    """Aggregate per-field fill/missing/invalid counts and fill rates across records."""
    stats: dict[str, dict[str, int]] = {}
    for fc in field_checks_list:
        for fname, state in fc.items():
            if state == "not_applicable":
                continue
            entry = stats.setdefault(fname, {"missing_count": 0, "applicable_count": 0})
            entry["applicable_count"] += 1
            if state != "filled":
                entry["missing_count"] += 1
    out: dict[str, dict[str, Any]] = {}
    for fname, entry in sorted(stats.items(), key=lambda kv: (-kv[1]["missing_count"], kv[0])):
        app = entry["applicable_count"]
        miss = entry["missing_count"]
        out[fname] = {
            "missing_count": miss,
            "applicable_count": app,
            "fill_rate_pct": round(((app - miss) / app) * 100.0, 1) if app > 0 else 100.0,
        }
    return out


async def _fetch_dsr_activity_assignees(
    db: "AsyncSession", activity_ids: list[int]
) -> dict[int, list[dict[str, Any]]]:
    if not activity_ids:
        return {}
    rows = (
        await db.execute(
            select(
                activity_assignments.c.activity_id,
                User.id,
                User.full_name,
                User.email,
                User.role,
            )
            .join(User, User.id == activity_assignments.c.user_id)
            .where(activity_assignments.c.activity_id.in_(activity_ids))
        )
    ).all()
    result: dict[int, list[dict[str, Any]]] = {}
    for aid, uid, fname, email, role in rows:
        result.setdefault(aid, []).append({
            "id": uid,
            "full_name": fname,
            "email": email,
            "role": _enum_str(role),
        })
    return result


# ── Unified Module Loader & Record Serializer/Auditor ────────────────────────

async def _query_and_evaluate_module(
    db: "AsyncSession",
    *,
    module: str,
    staff_terms: list[str],
    staff_id: int | None,
    start_dt: date | None,
    end_dt: date | None,
    status_filter: str | None,
    search: str | None = None,
    record_id: int | None = None,
    candidate_id: int | None = None,
    max_rows: int = MAX_AUDIT_SCAN,
) -> tuple[list[dict[str, Any]], int, bool, list[str]]:
    """
    Fetch rows for `module` with explicit staff joins, returning:
      (evaluated_items, total_matching_count, scan_capped, dynamic_fields_checked)
    Each item contains:
      record_id, entity_ref, staff_id, staff_name, staff_email, staff_role,
      status, created_at, updated_at, issues, field_snapshot, full_record
    """
    items: list[dict[str, Any]] = []
    dyn_checked: list[str] = []
    status_values = _parse_csv_lower(status_filter)
    search_pat = f"%{search.strip()}%" if search else None
    now_naive_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    if module == "screening":
        u = aliased(User)
        u_asg = aliased(User)
        req_dyn_fields, opt_dyn_fields = await _load_dynamic_fields(db, "screening")
        dyn_checked = [df.name for df in req_dyn_fields]
        conds: list[Any] = [CandidateScreening.is_deleted == False]
        if record_id is not None:
            conds.append(CandidateScreening.id == record_id)
        if candidate_id is not None:
            conds.append(CandidateScreening.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(CandidateScreening.screened_by_id == staff_id)
        _apply_status_filter(conds, CandidateScreening.status, status_values, coalesce_empty=True)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), Candidate.email.ilike(search_pat)))
        _apply_date_bounds(conds, CandidateScreening.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(
                CandidateScreening,
                Candidate.name,
                Candidate.email,
                Candidate.disability_details,
                u.full_name,
                u.email,
                u.role,
                CandidateAssignment.user_id,
                u_asg.full_name,
                u_asg.email,
                CandidateCounseling.status,
            )
            .join(Candidate, Candidate.id == CandidateScreening.candidate_id)
            .outerjoin(u, u.id == CandidateScreening.screened_by_id)
            .outerjoin(
                CandidateAssignment,
                and_(
                    CandidateAssignment.candidate_id == CandidateScreening.candidate_id,
                    CandidateAssignment.is_deleted == False,
                ),
            )
            .outerjoin(u_asg, u_asg.id == CandidateAssignment.user_id)
            .outerjoin(
                CandidateCounseling,
                and_(
                    CandidateCounseling.candidate_id == CandidateScreening.candidate_id,
                    CandidateCounseling.is_deleted == False,
                ),
            )
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(CandidateScreening.id))
                .join(Candidate, Candidate.id == CandidateScreening.candidate_id)
                .outerjoin(u, u.id == CandidateScreening.screened_by_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(CandidateScreening.id.desc()).limit(max_rows))).all()

        cand_ids = list({r[0].candidate_id for r in rows})
        doc_types_by_cand: dict[int, set[str]] = {}
        if cand_ids:
            doc_rows = (
                await db.execute(
                    select(CandidateDocument.candidate_id, CandidateDocument.document_type).where(
                        and_(
                            CandidateDocument.candidate_id.in_(cand_ids),
                            CandidateDocument.is_deleted == False,
                            CandidateDocument.is_active == True,
                        )
                    )
                )
            ).all()
            for d_cid, d_type in doc_rows:
                if d_type:
                    doc_types_by_cand.setdefault(d_cid, set()).add(str(d_type).strip().lower())

        for (
            scr,
            cname,
            cemail,
            c_dis_details,
            uname,
            uemail,
            urole,
            asg_uid,
            asg_name,
            asg_email,
            coun_st,
        ) in rows:
            up_docs = doc_types_by_cand.get(scr.candidate_id, set())
            issues, field_checks = evaluate_screening_record(
                scr,
                c_dis_details,
                up_docs,
                req_dyn_fields,
                opt_dyn_fields,
            )
            others_dict = scr.others if isinstance(scr.others, dict) else {}
            reason = others_dict.get("reason")
            comments = others_dict.get("comments")
            docs_dict = scr.documents_upload if isinstance(scr.documents_upload, dict) else {}
            missing_fields = [k for k, v in field_checks.items() if v not in ("filled", "not_applicable")]
            doc_status = {
                "resume": bool(docs_dict.get("resume")) or ("resume" in up_docs),
                "disability_certificate": (
                    bool(docs_dict.get("disability_certificate")) or ("disability_certificate" in up_docs)
                ),
                "degree_qualification": (
                    bool(docs_dict.get("degree_qualification"))
                    or ("degree_certificate" in up_docs)
                    or ("degree_qualification" in up_docs)
                ),
            }
            coun_label = coun_st or "Not Counselled"

            ident = _staff_identity(scr.screened_by_id, uname, uemail, urole)
            full_rec = {
                "id": scr.id,
                "candidate_id": scr.candidate_id,
                "candidate_name": cname,
                "candidate_email": cemail,
                "screened_by_id": scr.screened_by_id,
                "screened_by_name": ident["staff_name"] if scr.screened_by_id else None,
                "screened_by_email": uemail,
                "assigned_to_id": asg_uid,
                "assigned_to_name": asg_name,
                "assigned_to_email": asg_email,
                "status": scr.status,
                "counseling_status": coun_label,
                "reason": reason,
                "comments": comments,
                "source_of_info": others_dict.get("source_of_info"),
                "family_annual_income": others_dict.get("family_annual_income"),
                "ready_to_relocate_bangalore": others_dict.get("ready_to_relocate_bangalore"),
                "consent_status": scr.consent_status,
                "consent_at": _iso(scr.consent_at),
                "doc_status": doc_status,
                "missing_fields": missing_fields,
                "skills": scr.skills,
                "previous_training": scr.previous_training,
                "documents_upload": scr.documents_upload,
                "family_details": scr.family_details,
                "others": scr.others,
                "created_at": _iso(scr.created_at),
                "updated_at": _iso(scr.updated_at),
            }
            items.append({
                "record_id": scr.id,
                "entity_ref": f"Candidate #{scr.candidate_id} ({cname})",
                **ident,
                "assigned_to_id": asg_uid,
                "assigned_to_name": asg_name,
                "assigned_to_email": asg_email,
                "status": scr.status or "In Progress",
                "created_at": _iso(scr.created_at),
                "updated_at": _iso(scr.updated_at),
                "issues": issues,
                "field_checks": field_checks,
                "field_snapshot": {
                    "candidate_id": scr.candidate_id,
                    "candidate_name": cname,
                    "status": scr.status,
                    "counseling_status": coun_label,
                    "reason": reason,
                    "comments": comments,
                    "source_of_info": others_dict.get("source_of_info"),
                    "family_annual_income": others_dict.get("family_annual_income"),
                    "assigned_to_name": asg_name,
                    "consent_status": scr.consent_status,
                    "doc_status": doc_status,
                    "missing_fields": missing_fields,
                    "has_skills": not _is_empty(scr.skills),
                    "has_family_details": not _is_empty(scr.family_details),
                    "has_documents_upload": not _is_empty(scr.documents_upload) or bool(up_docs),
                    "has_previous_training": not _is_empty(scr.previous_training),
                },
                "full_record": full_rec,
            })

    elif module == "counseling":
        u = aliased(User)
        dyn_fields = await _load_required_dynamic_fields(db, "counseling")
        dyn_checked = [df.name for df in dyn_fields]
        conds = [CandidateCounseling.is_deleted == False]
        if record_id is not None:
            conds.append(CandidateCounseling.id == record_id)
        if candidate_id is not None:
            conds.append(CandidateCounseling.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(CandidateCounseling.counselor_id == staff_id)
        _apply_status_filter(conds, CandidateCounseling.status, status_values, coalesce_empty=True)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), Candidate.email.ilike(search_pat)))
        _apply_date_bounds(conds, CandidateCounseling.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u, free_text_cols=(CandidateCounseling.counselor_name,))
        if sf is not None:
            conds.append(sf)

        base = (
            select(CandidateCounseling, Candidate.name, Candidate.email, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == CandidateCounseling.candidate_id)
            .outerjoin(u, u.id == CandidateCounseling.counselor_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(CandidateCounseling.id))
                .join(Candidate, Candidate.id == CandidateCounseling.candidate_id)
                .outerjoin(u, u.id == CandidateCounseling.counselor_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(CandidateCounseling.id.desc()).limit(max_rows))).all()

        for coun, cname, cemail, uname, uemail, urole in rows:
            issues = []
            if coun.counselor_id is None and _is_empty(coun.counselor_name):
                issues.append("missing_counselor")
            elif coun.counselor_id is None:
                issues.append("missing_counselor_id")
            _check_field_value(issues, "status", coun.status)
            if coun.counseling_date is None:
                issues.append("missing_counseling_date")
            _check_field_value(issues, "feedback", coun.feedback)
            if _is_empty(coun.skills):
                issues.append("missing_skills")
            if _is_empty(coun.suitable_job_roles):
                issues.append("missing_suitable_job_roles")
            _check_dynamic_fields(issues, coun.others, dyn_fields)

            ident = _staff_identity(coun.counselor_id, uname, uemail, urole, fallback_name=coun.counselor_name)
            full_rec = {
                "id": coun.id,
                "candidate_id": coun.candidate_id,
                "candidate_name": cname,
                "candidate_email": cemail,
                "counselor_id": coun.counselor_id,
                "counselor_name": coun.counselor_name or uname,
                "counselor_email": uemail,
                "status": coun.status,
                "counseling_date": _iso(coun.counseling_date),
                "feedback": coun.feedback,
                "skills": coun.skills,
                "questions": coun.questions,
                "workexperience": coun.workexperience,
                "others": coun.others,
                "suitable_job_roles": coun.suitable_job_roles,
                "sub_status": coun.sub_status,
                "created_at": _iso(coun.created_at),
                "updated_at": _iso(coun.updated_at),
            }
            items.append({
                "record_id": coun.id,
                "entity_ref": f"Candidate #{coun.candidate_id} ({cname})",
                **ident,
                "status": coun.status,
                "created_at": _iso(coun.created_at),
                "updated_at": _iso(coun.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "candidate_id": coun.candidate_id,
                    "candidate_name": cname,
                    "status": coun.status,
                    "counseling_date": _iso(coun.counseling_date),
                    "has_feedback": not _is_empty(coun.feedback),
                    "has_skills": not _is_empty(coun.skills),
                    "suitable_job_roles": coun.suitable_job_roles,
                },
                "full_record": full_rec,
            })

    elif module == "candidates":
        u = aliased(User)
        conds = [Candidate.is_deleted == False]
        if record_id is not None:
            conds.append(Candidate.id == record_id)
        if candidate_id is not None:
            conds.append(Candidate.id == candidate_id)
        if staff_id is not None:
            conds.append(CandidateAssignment.user_id == staff_id)
        if status_values:
            if any(v in ("not_screened", "not screened", "unscreened") for v in status_values):
                conds.append(CandidateScreening.id.is_(None))
            elif status_values == ["screened"]:
                conds.append(CandidateScreening.id.is_not(None))
            else:
                _apply_status_filter(conds, CandidateScreening.status, status_values, coalesce_empty=True)
        if search_pat:
            conds.append(
                or_(Candidate.name.ilike(search_pat), Candidate.email.ilike(search_pat), Candidate.phone.ilike(search_pat))
            )
        _apply_date_bounds(conds, Candidate.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(
                Candidate,
                CandidateAssignment.user_id,
                CandidateAssignment.assigned_at,
                u.full_name,
                u.email,
                u.role,
                CandidateScreening.id,
                CandidateScreening.status,
                CandidateCounseling.id,
                CandidateCounseling.status,
            )
            .outerjoin(
                CandidateAssignment,
                and_(CandidateAssignment.candidate_id == Candidate.id, CandidateAssignment.is_deleted == False),
            )
            .outerjoin(u, u.id == CandidateAssignment.user_id)
            .outerjoin(
                CandidateScreening,
                and_(CandidateScreening.candidate_id == Candidate.id, CandidateScreening.is_deleted == False),
            )
            .outerjoin(
                CandidateCounseling,
                and_(CandidateCounseling.candidate_id == Candidate.id, CandidateCounseling.is_deleted == False),
            )
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(Candidate.id))
                .outerjoin(
                    CandidateAssignment,
                    and_(CandidateAssignment.candidate_id == Candidate.id, CandidateAssignment.is_deleted == False),
                )
                .outerjoin(u, u.id == CandidateAssignment.user_id)
                .outerjoin(
                    CandidateScreening,
                    and_(CandidateScreening.candidate_id == Candidate.id, CandidateScreening.is_deleted == False),
                )
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(Candidate.id.desc()).limit(max_rows))).all()

        for cand, assigned_uid, asg_at, uname, uemail, urole, scr_id, scr_st, coun_id, coun_st in rows:
            issues = []
            if assigned_uid is None:
                issues.append("unassigned_sourcing_owner")
            if cand.dob is None:
                issues.append("missing_dob")
            _check_field_value(issues, "phone", cand.phone)
            _check_field_value(issues, "city", cand.city)
            _check_field_value(issues, "state", cand.state)
            _check_field_value(issues, "disability_details", cand.disability_details, check_placeholder=False)
            _check_field_value(issues, "education_details", cand.education_details, check_placeholder=False)
            if _is_empty(cand.guardian_details):
                issues.append("missing_guardian_details")

            is_screened = scr_id is not None
            scr_label = (scr_st or "In Progress") if is_screened else "Not Screened"
            is_counselled = coun_id is not None
            coun_label = (coun_st or "pending") if is_counselled else "Not Counselled"
            asg_status = "Assigned" if assigned_uid is not None else "Unassigned"
            reg_naive = _to_naive_utc(cand.created_at)
            reg_date = reg_naive.strftime("%Y-%m-%d") if reg_naive else None
            reg_month = reg_naive.strftime("%Y-%m") if reg_naive else None

            ident = _staff_identity(assigned_uid, uname, uemail, urole)
            items.append({
                "record_id": cand.id,
                "entity_ref": f"Candidate #{cand.id} ({cand.name})",
                **ident,
                "assigned_to_id": assigned_uid,
                "assigned_to_name": uname,
                "assigned_to_email": uemail,
                "status": scr_label,
                "created_at": _iso(cand.created_at),
                "updated_at": _iso(cand.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "name": cand.name,
                    "email": cand.email,
                    "phone": cand.phone,
                    "city": cand.city,
                    "dob": _iso(cand.dob),
                    "registered_date": reg_date,
                    "registered_month": reg_month,
                    "is_screened": is_screened,
                    "screening_status": scr_label,
                    "is_counselled": is_counselled,
                    "counseling_status": coun_label,
                    "assignment_status": asg_status,
                    "assigned_to_name": uname,
                    "assigned_at": _iso(asg_at),
                    "has_disability_details": not _is_empty(cand.disability_details),
                    "has_education_details": not _is_empty(cand.education_details),
                },
                "full_record": {
                    "id": cand.id,
                    "name": cand.name,
                    "gender": cand.gender,
                    "email": cand.email,
                    "phone": cand.phone,
                    "whatsapp_number": cand.whatsapp_number,
                    "dob": _iso(cand.dob),
                    "pincode": cand.pincode,
                    "city": cand.city,
                    "district": cand.district,
                    "state": cand.state,
                    "guardian_details": cand.guardian_details,
                    "disability_details": cand.disability_details,
                    "education_details": cand.education_details,
                    "work_experience": cand.work_experience,
                    "other": cand.other,
                    "is_screened": is_screened,
                    "screening_status": scr_label,
                    "is_counselled": is_counselled,
                    "counseling_status": coun_label,
                    "assignment_status": asg_status,
                    "assigned_to_id": assigned_uid,
                    "assigned_to_name": uname,
                    "assigned_to_email": uemail,
                    "assigned_at": _iso(asg_at),
                    "registered_date": reg_date,
                    "registered_month": reg_month,
                    "created_at": _iso(cand.created_at),
                    "updated_at": _iso(cand.updated_at),
                },
            })

    elif module == "unscreened_candidates":
        u = aliased(User)
        u_by = aliased(User)
        conds = [Candidate.is_deleted == False, CandidateScreening.id.is_(None)]
        if record_id is not None:
            conds.append(Candidate.id == record_id)
        if candidate_id is not None:
            conds.append(Candidate.id == candidate_id)
        if staff_id is not None:
            conds.append(CandidateAssignment.user_id == staff_id)
        if status_values:
            if "assigned" in status_values and "unassigned" not in status_values:
                conds.append(CandidateAssignment.user_id.is_not(None))
            elif "unassigned" in status_values and "assigned" not in status_values:
                conds.append(CandidateAssignment.user_id.is_(None))
        if search_pat:
            conds.append(
                or_(
                    Candidate.name.ilike(search_pat),
                    Candidate.email.ilike(search_pat),
                    Candidate.phone.ilike(search_pat),
                    Candidate.city.ilike(search_pat),
                )
            )
        _apply_date_bounds(conds, Candidate.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(
                Candidate,
                CandidateAssignment.user_id,
                CandidateAssignment.assigned_at,
                u.full_name,
                u.email,
                u.role,
                u_by.full_name,
            )
            .outerjoin(
                CandidateScreening,
                and_(CandidateScreening.candidate_id == Candidate.id, CandidateScreening.is_deleted == False),
            )
            .outerjoin(
                CandidateAssignment,
                and_(CandidateAssignment.candidate_id == Candidate.id, CandidateAssignment.is_deleted == False),
            )
            .outerjoin(u, u.id == CandidateAssignment.user_id)
            .outerjoin(u_by, u_by.id == CandidateAssignment.assigned_by_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(Candidate.id))
                .outerjoin(
                    CandidateScreening,
                    and_(CandidateScreening.candidate_id == Candidate.id, CandidateScreening.is_deleted == False),
                )
                .outerjoin(
                    CandidateAssignment,
                    and_(CandidateAssignment.candidate_id == Candidate.id, CandidateAssignment.is_deleted == False),
                )
                .outerjoin(u, u.id == CandidateAssignment.user_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(Candidate.created_at.desc(), Candidate.id.desc()).limit(max_rows))).all()

        for cand, assigned_uid, asg_at, uname, uemail, urole, asg_by_name in rows:
            is_assigned = assigned_uid is not None
            asg_status = "Assigned" if is_assigned else "Unassigned"
            reg_naive = _to_naive_utc(cand.created_at)
            asg_naive = _to_naive_utc(asg_at)
            reg_date = reg_naive.strftime("%Y-%m-%d") if reg_naive else None
            reg_month = reg_naive.strftime("%Y-%m") if reg_naive else None
            days_reg = max(0, (now_naive_utc - reg_naive).days) if reg_naive else None
            days_asg = max(0, (now_naive_utc - asg_naive).days) if asg_naive else None

            issues = []
            if not is_assigned:
                issues.append("unassigned_no_staff")
                if days_reg is not None and days_reg > 30:
                    issues.append("unassigned_waiting_over_30d")
                elif days_reg is not None and days_reg > 7:
                    issues.append("unassigned_waiting_over_7d")
            else:
                wait_days = days_asg if days_asg is not None else days_reg
                if wait_days is not None and wait_days > 30:
                    issues.append("assigned_not_screened_over_30d")
                elif wait_days is not None and wait_days > 7:
                    issues.append("assigned_not_screened_over_7d")

            ident = {
                "staff_id": assigned_uid,
                "staff_name": uname or ("Unassigned (No Staff)" if not is_assigned else f"User #{assigned_uid}"),
                "staff_email": uemail,
                "staff_role": _enum_str(urole),
            }
            items.append({
                "record_id": cand.id,
                "entity_ref": f"Candidate #{cand.id} ({cand.name})",
                **ident,
                "assigned_to_id": assigned_uid,
                "assigned_to_name": uname,
                "assigned_to_email": uemail,
                "status": asg_status,
                "created_at": _iso(cand.created_at),
                "updated_at": _iso(cand.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "name": cand.name,
                    "email": cand.email,
                    "phone": cand.phone,
                    "city": cand.city,
                    "registered_date": reg_date,
                    "registered_month": reg_month,
                    "days_since_registered": days_reg,
                    "assignment_status": asg_status,
                    "assigned_to_name": uname,
                    "assigned_at": _iso(asg_at),
                    "days_since_assigned": days_asg,
                },
                "full_record": {
                    "id": cand.id,
                    "name": cand.name,
                    "gender": cand.gender,
                    "email": cand.email,
                    "phone": cand.phone,
                    "city": cand.city,
                    "state": cand.state,
                    "registered_at": _iso(cand.created_at),
                    "registered_date": reg_date,
                    "registered_month": reg_month,
                    "days_since_registered": days_reg,
                    "screening_status": "Not Screened",
                    "assignment_status": asg_status,
                    "assigned_to_id": assigned_uid,
                    "assigned_to_name": uname,
                    "assigned_to_email": uemail,
                    "assigned_by_name": asg_by_name,
                    "assigned_at": _iso(asg_at),
                    "days_since_assigned": days_asg,
                    "created_at": _iso(cand.created_at),
                    "updated_at": _iso(cand.updated_at),
                },
            })

    elif module == "documents":
        u = aliased(User)
        conds = [CandidateDocument.is_deleted == False]
        if record_id is not None:
            conds.append(CandidateDocument.id == record_id)
        if candidate_id is not None:
            conds.append(CandidateDocument.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(CandidateDocument.uploaded_by_id == staff_id)
        _apply_status_filter(conds, CandidateDocument.document_type, status_values)
        if search_pat:
            conds.append(or_(CandidateDocument.document_name.ilike(search_pat), Candidate.name.ilike(search_pat)))
        _apply_date_bounds(conds, CandidateDocument.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(CandidateDocument, Candidate.name, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == CandidateDocument.candidate_id)
            .outerjoin(u, u.id == CandidateDocument.uploaded_by_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(CandidateDocument.id))
                .join(Candidate, Candidate.id == CandidateDocument.candidate_id)
                .outerjoin(u, u.id == CandidateDocument.uploaded_by_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(CandidateDocument.id.desc()).limit(max_rows))).all()

        for doc, cname, uname, uemail, urole in rows:
            issues = []
            if doc.uploaded_by_id is None and doc.document_source != "candidate":
                issues.append("missing_uploaded_by")
            _check_field_value(issues, "file_path", doc.file_path)
            if doc.file_size is None or doc.file_size <= 0:
                issues.append("missing_or_zero_file_size")
            if _is_empty(doc.mime_type):
                issues.append("missing_mime_type")

            ident = _staff_identity(
                doc.uploaded_by_id,
                uname,
                uemail,
                urole,
                fallback_name="Candidate Self-Upload" if doc.uploaded_by_id is None and doc.document_source == "candidate" else None,
            )
            items.append({
                "record_id": doc.id,
                "entity_ref": f"Candidate #{doc.candidate_id} ({cname}) - {doc.document_type}",
                **ident,
                "status": doc.document_type,
                "created_at": _iso(doc.created_at),
                "updated_at": _iso(doc.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "document_name": doc.document_name,
                    "document_type": doc.document_type,
                    "document_source": doc.document_source,
                    "file_size": doc.file_size,
                    "is_active": doc.is_active,
                },
                "full_record": {
                    "id": doc.id,
                    "candidate_id": doc.candidate_id,
                    "candidate_name": cname,
                    "document_type": doc.document_type,
                    "document_name": doc.document_name,
                    "document_source": doc.document_source,
                    "file_path": doc.file_path,
                    "file_size": doc.file_size,
                    "mime_type": doc.mime_type,
                    "description": doc.description,
                    "is_active": doc.is_active,
                    "uploaded_by_id": doc.uploaded_by_id,
                    "uploaded_by_name": uname,
                    "uploaded_by_email": uemail,
                    "created_at": _iso(doc.created_at),
                    "updated_at": _iso(doc.updated_at),
                },
            })

    elif module == "training_batches":
        u = aliased(User)
        conds = [TrainingBatch.is_deleted == False]
        if record_id is not None:
            conds.append(TrainingBatch.id == record_id)
        if staff_id is not None:
            conds.append(TrainingBatch.owner_id == staff_id)
        _apply_status_filter(conds, TrainingBatch.status, status_values)
        if search_pat:
            conds.append(TrainingBatch.batch_name.ilike(search_pat))
        _apply_date_bounds(conds, TrainingBatch.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(TrainingBatch, u.full_name, u.email, u.role)
            .outerjoin(u, u.id == TrainingBatch.owner_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(TrainingBatch.id))
                .outerjoin(u, u.id == TrainingBatch.owner_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(TrainingBatch.id.desc()).limit(max_rows))).all()

        for b, uname, uemail, urole in rows:
            issues = []
            if b.owner_id is None:
                issues.append("missing_owner")
            if b.start_date is None:
                issues.append("missing_start_date")
            if b.approx_close_date is None:
                issues.append("missing_approx_close_date")
            if b.start_date and b.approx_close_date and b.approx_close_date < b.start_date:
                issues.append("close_date_before_start_date")
            if _is_empty(b.courses):
                issues.append("missing_courses")
            if _is_empty(b.disability_types):
                issues.append("missing_disability_types")

            ident = _staff_identity(b.owner_id, uname, uemail, urole)
            items.append({
                "record_id": b.id,
                "entity_ref": f"Batch #{b.id} ({b.batch_name})",
                **ident,
                "status": b.status,
                "created_at": _iso(b.created_at),
                "updated_at": _iso(b.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "batch_name": b.batch_name,
                    "status": b.status,
                    "start_date": _iso(b.start_date),
                    "approx_close_date": _iso(b.approx_close_date),
                    "has_courses": not _is_empty(b.courses),
                },
                "full_record": {
                    "id": b.id,
                    "batch_name": b.batch_name,
                    "status": b.status,
                    "owner_id": b.owner_id,
                    "owner_name": uname,
                    "owner_email": uemail,
                    "start_date": _iso(b.start_date),
                    "approx_close_date": _iso(b.approx_close_date),
                    "total_extension_days": b.total_extension_days,
                    "disability_types": b.disability_types,
                    "courses": b.courses,
                    "duration": b.duration,
                    "other": b.other,
                    "created_at": _iso(b.created_at),
                    "updated_at": _iso(b.updated_at),
                },
            })

    elif module == "training_allocations":
        u = aliased(User)
        conds = [TrainingCandidateAllocation.is_deleted == False]
        if record_id is not None:
            conds.append(TrainingCandidateAllocation.id == record_id)
        if candidate_id is not None:
            conds.append(TrainingCandidateAllocation.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(TrainingBatch.owner_id == staff_id)
        _apply_status_filter(conds, TrainingCandidateAllocation.status, status_values)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), TrainingBatch.batch_name.ilike(search_pat)))
        _apply_date_bounds(conds, TrainingCandidateAllocation.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(TrainingCandidateAllocation, Candidate.name, TrainingBatch.batch_name, TrainingBatch.owner_id, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == TrainingCandidateAllocation.candidate_id)
            .join(TrainingBatch, TrainingBatch.id == TrainingCandidateAllocation.batch_id)
            .outerjoin(u, u.id == TrainingBatch.owner_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(TrainingCandidateAllocation.id))
                .join(Candidate, Candidate.id == TrainingCandidateAllocation.candidate_id)
                .join(TrainingBatch, TrainingBatch.id == TrainingCandidateAllocation.batch_id)
                .outerjoin(u, u.id == TrainingBatch.owner_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(TrainingCandidateAllocation.id.desc()).limit(max_rows))).all()

        for a, cname, bname, owner_id, uname, uemail, urole in rows:
            issues = []
            if owner_id is None:
                issues.append("batch_missing_owner")
            if a.is_dropout and _is_empty(a.dropout_remark):
                issues.append("dropout_missing_remark")
            if a.is_dropout and (a.status or "").lower() != "dropped_out":
                issues.append("dropout_flag_mismatch")
            elif not a.is_dropout and (a.status or "").lower() == "dropped_out":
                issues.append("dropout_flag_mismatch")

            ident = _staff_identity(owner_id, uname, uemail, urole)
            items.append({
                "record_id": a.id,
                "entity_ref": f"{cname} in {bname}",
                **ident,
                "status": a.status,
                "created_at": _iso(a.created_at),
                "updated_at": _iso(a.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "candidate_id": a.candidate_id,
                    "candidate_name": cname,
                    "batch_id": a.batch_id,
                    "batch_name": bname,
                    "status": a.status,
                    "is_dropout": a.is_dropout,
                    "dropout_remark": a.dropout_remark,
                },
                "full_record": {
                    "id": a.id,
                    "batch_id": a.batch_id,
                    "batch_name": bname,
                    "candidate_id": a.candidate_id,
                    "candidate_name": cname,
                    "batch_owner_id": owner_id,
                    "batch_owner_name": uname,
                    "batch_owner_email": uemail,
                    "status": a.status,
                    "is_dropout": a.is_dropout,
                    "dropout_remark": a.dropout_remark,
                    "others": a.others,
                    "created_at": _iso(a.created_at),
                    "updated_at": _iso(a.updated_at),
                },
            })

    elif module == "attendance":
        u_plan = aliased(User)
        u_batch = aliased(User)
        conds = [TrainingAttendance.is_deleted == False]
        if record_id is not None:
            conds.append(TrainingAttendance.id == record_id)
        if candidate_id is not None:
            conds.append(TrainingAttendance.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(or_(TrainingBatchPlan.trainer_user_id == staff_id, TrainingBatch.owner_id == staff_id))
        _apply_status_filter(conds, TrainingAttendance.status, status_values)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), TrainingBatch.batch_name.ilike(search_pat)))
        _apply_date_bounds(conds, TrainingAttendance.date, start_dt, end_dt)
        sf = _staff_filter_clause(
            staff_terms,
            user_alias=u_plan,
            free_text_cols=(TrainingBatchPlan.trainer, u_batch.full_name, u_batch.email),
        )
        if sf is not None:
            conds.append(sf)

        base = (
            select(
                TrainingAttendance,
                Candidate.name,
                TrainingBatch.batch_name,
                TrainingBatch.owner_id,
                TrainingBatchPlan.trainer_user_id,
                TrainingBatchPlan.trainer,
                u_plan.full_name,
                u_plan.email,
                u_plan.role,
                u_batch.full_name,
                u_batch.email,
                u_batch.role,
            )
            .join(Candidate, Candidate.id == TrainingAttendance.candidate_id)
            .join(TrainingBatch, TrainingBatch.id == TrainingAttendance.batch_id)
            .outerjoin(TrainingBatchPlan, TrainingBatchPlan.id == TrainingAttendance.period_id)
            .outerjoin(u_plan, u_plan.id == TrainingBatchPlan.trainer_user_id)
            .outerjoin(u_batch, u_batch.id == TrainingBatch.owner_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(TrainingAttendance.id))
                .join(Candidate, Candidate.id == TrainingAttendance.candidate_id)
                .join(TrainingBatch, TrainingBatch.id == TrainingAttendance.batch_id)
                .outerjoin(TrainingBatchPlan, TrainingBatchPlan.id == TrainingAttendance.period_id)
                .outerjoin(u_plan, u_plan.id == TrainingBatchPlan.trainer_user_id)
                .outerjoin(u_batch, u_batch.id == TrainingBatch.owner_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(TrainingAttendance.date.desc(), TrainingAttendance.id.desc()).limit(max_rows))).all()

        for att, cname, bname, b_oid, p_uid, p_trainer, pu_name, pu_email, pu_role, bu_name, bu_email, bu_role in rows:
            issues = []
            eff_uid = p_uid if p_uid is not None else b_oid
            eff_name = pu_name or p_trainer or bu_name
            eff_email = pu_email if p_uid is not None else bu_email
            eff_role = pu_role if p_uid is not None else bu_role
            if eff_uid is None and _is_empty(p_trainer):
                issues.append("missing_trainer_and_batch_owner")
            if (att.status or "").lower() not in ("present", "absent", "late", "half_day"):
                issues.append(f"invalid_status:{att.status}")
            if (att.status or "").lower() == "absent" and _is_empty(att.remarks):
                issues.append("absent_missing_remarks")

            ident = _staff_identity(eff_uid, eff_name, eff_email, eff_role)
            items.append({
                "record_id": att.id,
                "entity_ref": f"{cname} | {bname} | {att.date}",
                **ident,
                "status": att.status,
                "created_at": _iso(att.created_at),
                "updated_at": _iso(att.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "date": _iso(att.date),
                    "candidate_name": cname,
                    "batch_name": bname,
                    "status": att.status,
                    "period_id": att.period_id,
                    "remarks": att.remarks,
                },
                "full_record": {
                    "id": att.id,
                    "batch_id": att.batch_id,
                    "batch_name": bname,
                    "candidate_id": att.candidate_id,
                    "candidate_name": cname,
                    "date": _iso(att.date),
                    "period_id": att.period_id,
                    "status": att.status,
                    "remarks": att.remarks,
                    "trainer_notes": att.trainer_notes,
                    "attributed_staff_id": eff_uid,
                    "attributed_staff_name": ident["staff_name"],
                    "attributed_staff_email": eff_email,
                    "created_at": _iso(att.created_at),
                    "updated_at": _iso(att.updated_at),
                },
            })

    elif module == "training_assignments":
        u = aliased(User)
        conds = [TrainingAssignment.is_deleted == False]
        if record_id is not None:
            conds.append(TrainingAssignment.id == record_id)
        if candidate_id is not None:
            conds.append(TrainingAssignment.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(TrainingAssignment.trainer_id == staff_id)
        if search_pat:
            conds.append(or_(TrainingAssignment.assignment_name.ilike(search_pat), Candidate.name.ilike(search_pat)))
        _apply_date_bounds(conds, TrainingAssignment.assignment_date, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(TrainingAssignment, Candidate.name, TrainingBatch.batch_name, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == TrainingAssignment.candidate_id)
            .join(TrainingBatch, TrainingBatch.id == TrainingAssignment.batch_id)
            .outerjoin(u, u.id == TrainingAssignment.trainer_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(TrainingAssignment.id))
                .join(Candidate, Candidate.id == TrainingAssignment.candidate_id)
                .join(TrainingBatch, TrainingBatch.id == TrainingAssignment.batch_id)
                .outerjoin(u, u.id == TrainingAssignment.trainer_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(TrainingAssignment.id.desc()).limit(max_rows))).all()

        for ta, cname, bname, uname, uemail, urole in rows:
            issues = []
            if ta.trainer_id is None:
                issues.append("missing_trainer_id")
            if ta.max_marks <= 0 or ta.marks_obtained < 0 or ta.marks_obtained > ta.max_marks:
                issues.append("invalid_marks")
            if ta.submission_date is None:
                issues.append("missing_submission_date")
            if _is_empty(ta.course_name):
                issues.append("missing_course_name")

            ident = _staff_identity(ta.trainer_id, uname, uemail, urole)
            items.append({
                "record_id": ta.id,
                "entity_ref": f"{ta.assignment_name} ({cname})",
                **ident,
                "status": "submitted" if ta.submission_date else "pending",
                "created_at": _iso(ta.created_at),
                "updated_at": _iso(ta.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "assignment_name": ta.assignment_name,
                    "candidate_name": cname,
                    "batch_name": bname,
                    "marks_obtained": ta.marks_obtained,
                    "max_marks": ta.max_marks,
                    "submission_date": _iso(ta.submission_date),
                },
                "full_record": {
                    "id": ta.id,
                    "batch_id": ta.batch_id,
                    "batch_name": bname,
                    "candidate_id": ta.candidate_id,
                    "candidate_name": cname,
                    "trainer_id": ta.trainer_id,
                    "trainer_name": uname,
                    "trainer_email": uemail,
                    "assignment_name": ta.assignment_name,
                    "description": ta.description,
                    "course_name": ta.course_name,
                    "course_marks": ta.course_marks,
                    "marks_obtained": ta.marks_obtained,
                    "max_marks": ta.max_marks,
                    "assignment_date": _iso(ta.assignment_date),
                    "submission_date": _iso(ta.submission_date),
                    "others": ta.others,
                    "created_at": _iso(ta.created_at),
                    "updated_at": _iso(ta.updated_at),
                },
            })

    elif module == "mock_interviews":
        u = aliased(User)
        conds = [TrainingMockInterview.is_deleted == False]
        if record_id is not None:
            conds.append(TrainingMockInterview.id == record_id)
        if candidate_id is not None:
            conds.append(TrainingMockInterview.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(TrainingMockInterview.interviewer_id == staff_id)
        _apply_status_filter(conds, TrainingMockInterview.status, status_values)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), TrainingBatch.batch_name.ilike(search_pat)))
        _apply_date_bounds(conds, TrainingMockInterview.interview_date, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u, free_text_cols=(TrainingMockInterview.interviewer_name,))
        if sf is not None:
            conds.append(sf)

        base = (
            select(TrainingMockInterview, Candidate.name, TrainingBatch.batch_name, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == TrainingMockInterview.candidate_id)
            .join(TrainingBatch, TrainingBatch.id == TrainingMockInterview.batch_id)
            .outerjoin(u, u.id == TrainingMockInterview.interviewer_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(TrainingMockInterview.id))
                .join(Candidate, Candidate.id == TrainingMockInterview.candidate_id)
                .join(TrainingBatch, TrainingBatch.id == TrainingMockInterview.batch_id)
                .outerjoin(u, u.id == TrainingMockInterview.interviewer_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(TrainingMockInterview.id.desc()).limit(max_rows))).all()

        for m, cname, bname, uname, uemail, urole in rows:
            issues = []
            if m.interviewer_id is None and _is_empty(m.interviewer_name):
                issues.append("missing_interviewer")
            elif m.interviewer_id is None:
                issues.append("missing_interviewer_id")
            st = (m.status or "").lower()
            if st in ("cleared", "re-test", "rejected"):
                if m.overall_rating is None:
                    issues.append("completed_missing_rating")
                if _is_empty(m.feedback) or _is_placeholder(m.feedback):
                    issues.append("completed_missing_feedback")
                if _is_empty(m.skills):
                    issues.append("completed_missing_skills")
            if m.overall_rating is not None and (m.overall_rating < 0 or m.overall_rating > 10):
                issues.append("rating_out_of_range")

            ident = _staff_identity(m.interviewer_id, uname, uemail, urole, fallback_name=m.interviewer_name)
            items.append({
                "record_id": m.id,
                "entity_ref": f"{cname} | {bname}",
                **ident,
                "status": m.status,
                "created_at": _iso(m.created_at),
                "updated_at": _iso(m.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "candidate_name": cname,
                    "batch_name": bname,
                    "status": m.status,
                    "overall_rating": m.overall_rating,
                    "has_feedback": not _is_empty(m.feedback),
                    "has_skills": not _is_empty(m.skills),
                    "interview_date": _iso(m.interview_date),
                },
                "full_record": {
                    "id": m.id,
                    "batch_id": m.batch_id,
                    "batch_name": bname,
                    "candidate_id": m.candidate_id,
                    "candidate_name": cname,
                    "interviewer_id": m.interviewer_id,
                    "interviewer_name": m.interviewer_name or uname,
                    "interviewer_email": uemail,
                    "interview_date": _iso(m.interview_date),
                    "interview_type": m.interview_type,
                    "interview_category": m.interview_category,
                    "status": m.status,
                    "overall_rating": m.overall_rating,
                    "feedback": m.feedback,
                    "skills": m.skills,
                    "questions": m.questions,
                    "others": m.others,
                    "duration_minutes": m.duration_minutes,
                    "created_at": _iso(m.created_at),
                    "updated_at": _iso(m.updated_at),
                },
            })

    elif module == "candidate_analysis":
        u = aliased(User)
        conds = [TrainingCandidateAnalysis.is_deleted == False]
        if record_id is not None:
            conds.append(TrainingCandidateAnalysis.id == record_id)
        if candidate_id is not None:
            conds.append(TrainingCandidateAnalysis.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(TrainingBatch.owner_id == staff_id)
        _apply_status_filter(conds, TrainingCandidateAnalysis.status, status_values)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), TrainingBatch.batch_name.ilike(search_pat)))
        _apply_date_bounds(conds, TrainingCandidateAnalysis.analysis_date, start_dt, end_dt)
        sf = _staff_filter_clause(
            staff_terms, user_alias=u, free_text_cols=(TrainingCandidateAnalysis.analyst_name,)
        )
        if sf is not None:
            conds.append(sf)

        base = (
            select(TrainingCandidateAnalysis, Candidate.name, TrainingBatch.batch_name, TrainingBatch.owner_id, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == TrainingCandidateAnalysis.candidate_id)
            .join(TrainingBatch, TrainingBatch.id == TrainingCandidateAnalysis.batch_id)
            .outerjoin(u, u.id == TrainingBatch.owner_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(TrainingCandidateAnalysis.id))
                .join(Candidate, Candidate.id == TrainingCandidateAnalysis.candidate_id)
                .join(TrainingBatch, TrainingBatch.id == TrainingCandidateAnalysis.batch_id)
                .outerjoin(u, u.id == TrainingBatch.owner_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(TrainingCandidateAnalysis.id.desc()).limit(max_rows))).all()

        for ca, cname, bname, owner_id, uname, uemail, urole in rows:
            issues = []
            if _is_empty(ca.analyst_name):
                issues.append("missing_analyst_name")
            _check_field_value(issues, "strengths", ca.strengths)
            _check_field_value(issues, "weaknesses", ca.weaknesses)
            if _is_empty(ca.skills):
                issues.append("missing_skills")
            if (ca.status or "").lower() == "completed":
                _check_field_value(issues, "opportunities", ca.opportunities)
                _check_field_value(issues, "threats", ca.threats)

            ident = _staff_identity(
                None if ca.analyst_name else owner_id,
                ca.analyst_name or uname,
                None if ca.analyst_name else uemail,
                None if ca.analyst_name else urole,
            )
            items.append({
                "record_id": ca.id,
                "entity_ref": f"{cname} | {bname}",
                **ident,
                "status": ca.status,
                "created_at": _iso(ca.created_at),
                "updated_at": _iso(ca.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "candidate_name": cname,
                    "batch_name": bname,
                    "analyst_name": ca.analyst_name,
                    "recommendation": ca.recommendation,
                    "status": ca.status,
                },
                "full_record": {
                    "id": ca.id,
                    "batch_id": ca.batch_id,
                    "batch_name": bname,
                    "candidate_id": ca.candidate_id,
                    "candidate_name": cname,
                    "analyst_name": ca.analyst_name,
                    "batch_owner_id": owner_id,
                    "batch_owner_name": uname,
                    "analysis_date": _iso(ca.analysis_date),
                    "skills": ca.skills,
                    "strengths": ca.strengths,
                    "weaknesses": ca.weaknesses,
                    "opportunities": ca.opportunities,
                    "threats": ca.threats,
                    "recommendation": ca.recommendation,
                    "status": ca.status,
                    "other": ca.other,
                    "created_at": _iso(ca.created_at),
                    "updated_at": _iso(ca.updated_at),
                },
            })

    elif module == "job_roles":
        u = aliased(User)
        conds = [JobRole.is_deleted == False]
        if record_id is not None:
            conds.append(JobRole.id == record_id)
        if staff_id is not None:
            conds.append(JobRole.created_by_id == staff_id)
        _apply_status_filter(conds, JobRole.status, status_values)
        if search_pat:
            conds.append(or_(JobRole.title.ilike(search_pat), Company.name.ilike(search_pat)))
        _apply_date_bounds(conds, JobRole.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(JobRole, Company.name, u.full_name, u.email, u.role)
            .join(Company, Company.id == JobRole.company_id)
            .outerjoin(u, u.id == JobRole.created_by_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(JobRole.id))
                .join(Company, Company.id == JobRole.company_id)
                .outerjoin(u, u.id == JobRole.created_by_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(JobRole.id.desc()).limit(max_rows))).all()

        for jr, comp_name, uname, uemail, urole in rows:
            issues = []
            if jr.created_by_id is None:
                issues.append("missing_created_by")
            _check_field_value(issues, "description", jr.description)
            if jr.no_of_vacancies is None or jr.no_of_vacancies <= 0:
                issues.append("missing_or_invalid_vacancies")
            if _is_empty(jr.location):
                issues.append("missing_location")
            if _is_empty(jr.salary_range):
                issues.append("missing_salary_range")
            if _is_empty(jr.requirements):
                issues.append("missing_requirements")
            if jr.close_date is None and _enum_str(jr.status) == "active":
                issues.append("active_role_missing_close_date")

            ident = _staff_identity(jr.created_by_id, uname, uemail, urole)
            st_val = _enum_str(jr.status)
            items.append({
                "record_id": jr.id,
                "entity_ref": f"{jr.title} ({comp_name})",
                **ident,
                "status": st_val,
                "created_at": _iso(jr.created_at),
                "updated_at": _iso(jr.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "title": jr.title,
                    "company_name": comp_name,
                    "status": st_val,
                    "no_of_vacancies": jr.no_of_vacancies,
                    "close_date": _iso(jr.close_date),
                },
                "full_record": {
                    "id": jr.id,
                    "title": jr.title,
                    "company_id": jr.company_id,
                    "company_name": comp_name,
                    "contact_id": jr.contact_id,
                    "created_by_id": jr.created_by_id,
                    "created_by_name": uname,
                    "created_by_email": uemail,
                    "status": st_val,
                    "no_of_vacancies": jr.no_of_vacancies,
                    "close_date": _iso(jr.close_date),
                    "description": jr.description,
                    "location": jr.location,
                    "salary_range": jr.salary_range,
                    "experience": jr.experience,
                    "requirements": jr.requirements,
                    "job_details": jr.job_details,
                    "created_at": _iso(jr.created_at),
                    "updated_at": _iso(jr.updated_at),
                },
            })

    elif module == "placement_mappings":
        u = aliased(User)
        conds = [PlacementMapping.is_deleted == False]
        if record_id is not None:
            conds.append(PlacementMapping.id == record_id)
        if candidate_id is not None:
            conds.append(PlacementMapping.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(PlacementMapping.mapped_by_id == staff_id)
        _apply_status_filter(conds, PlacementMapping.status, status_values)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), JobRole.title.ilike(search_pat), Company.name.ilike(search_pat)))
        _apply_date_bounds(conds, PlacementMapping.mapped_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(PlacementMapping, Candidate.name, JobRole.title, Company.name, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == PlacementMapping.candidate_id)
            .join(JobRole, JobRole.id == PlacementMapping.job_role_id)
            .join(Company, Company.id == JobRole.company_id)
            .outerjoin(u, u.id == PlacementMapping.mapped_by_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(PlacementMapping.id))
                .join(Candidate, Candidate.id == PlacementMapping.candidate_id)
                .join(JobRole, JobRole.id == PlacementMapping.job_role_id)
                .join(Company, Company.id == JobRole.company_id)
                .outerjoin(u, u.id == PlacementMapping.mapped_by_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(PlacementMapping.id.desc()).limit(max_rows))).all()

        for pm, cname, jtitle, comp_name, uname, uemail, urole in rows:
            issues = []
            st_val = _enum_str(pm.status)
            if pm.mapped_by_id is None:
                issues.append("missing_mapped_by")
            if pm.match_score is None:
                issues.append("missing_match_score")
            if _is_empty(pm.notes) or _is_placeholder(pm.notes):
                issues.append("missing_or_placeholder_notes")
            if not pm.is_active and _is_empty(pm.unmapped_reason):
                issues.append("inactive_missing_unmapped_reason")

            ident = _staff_identity(pm.mapped_by_id, uname, uemail, urole)
            items.append({
                "record_id": pm.id,
                "entity_ref": f"{cname} -> {jtitle} ({comp_name})",
                **ident,
                "status": st_val,
                "created_at": _iso(pm.created_at),
                "updated_at": _iso(pm.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "candidate_name": cname,
                    "job_title": jtitle,
                    "company_name": comp_name,
                    "stage": st_val,
                    "match_score": pm.match_score,
                    "is_active": pm.is_active,
                    "mapped_at": _iso(pm.mapped_at),
                },
                "full_record": {
                    "id": pm.id,
                    "candidate_id": pm.candidate_id,
                    "candidate_name": cname,
                    "job_role_id": pm.job_role_id,
                    "job_title": jtitle,
                    "company_name": comp_name,
                    "mapped_by_id": pm.mapped_by_id,
                    "mapped_by_name": uname,
                    "mapped_by_email": uemail,
                    "status": st_val,
                    "priority": pm.priority,
                    "match_score": pm.match_score,
                    "score_source": pm.score_source,
                    "notes": pm.notes,
                    "source": pm.source,
                    "is_active": pm.is_active,
                    "unmapped_reason": pm.unmapped_reason,
                    "mapped_at": _iso(pm.mapped_at),
                    "created_at": _iso(pm.created_at),
                    "updated_at": _iso(pm.updated_at),
                },
            })

    elif module == "placement_interviews":
        u_int = aliased(User)
        u_sch = aliased(User)
        conds = [PlacementInterview.is_deleted == False]
        if record_id is not None:
            conds.append(PlacementInterview.id == record_id)
        if candidate_id is not None:
            conds.append(PlacementInterview.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(or_(PlacementInterview.interviewer_id == staff_id, PlacementInterview.scheduled_by_id == staff_id))
        _apply_status_filter(conds, PlacementInterview.result, status_values)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), JobRole.title.ilike(search_pat)))
        _apply_date_bounds(conds, PlacementInterview.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(
            staff_terms,
            user_alias=u_int,
            free_text_cols=(PlacementInterview.interviewer_name, u_sch.full_name, u_sch.email),
        )
        if sf is not None:
            conds.append(sf)

        base = (
            select(
                PlacementInterview, Candidate.name, JobRole.title,
                u_int.full_name, u_int.email, u_int.role,
                u_sch.full_name, u_sch.email, u_sch.role,
            )
            .join(Candidate, Candidate.id == PlacementInterview.candidate_id)
            .join(JobRole, JobRole.id == PlacementInterview.job_role_id)
            .outerjoin(u_int, u_int.id == PlacementInterview.interviewer_id)
            .outerjoin(u_sch, u_sch.id == PlacementInterview.scheduled_by_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(PlacementInterview.id))
                .join(Candidate, Candidate.id == PlacementInterview.candidate_id)
                .join(JobRole, JobRole.id == PlacementInterview.job_role_id)
                .outerjoin(u_int, u_int.id == PlacementInterview.interviewer_id)
                .outerjoin(u_sch, u_sch.id == PlacementInterview.scheduled_by_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(PlacementInterview.id.desc()).limit(max_rows))).all()

        for iv, cname, jtitle, iu_name, iu_email, iu_role, su_name, su_email, su_role in rows:
            issues = []
            res_val = _enum_str(iv.result)
            eff_uid = iv.interviewer_id if iv.interviewer_id is not None else iv.scheduled_by_id
            eff_name = iu_name or iv.interviewer_name or su_name
            eff_email = iu_email if iv.interviewer_id is not None else su_email
            eff_role = iu_role if iv.interviewer_id is not None else su_role
            if iv.interviewer_id is None and _is_empty(iv.interviewer_name) and iv.scheduled_by_id is None:
                issues.append("missing_interviewer_and_scheduler")
            if iv.scheduled_at is None:
                issues.append("missing_scheduled_at")
            if res_val in ("passed", "failed"):
                if iv.conducted_at is None:
                    issues.append("completed_missing_conducted_at")
                if _is_empty(iv.feedback) or _is_placeholder(iv.feedback):
                    issues.append("completed_missing_feedback")
                if iv.score is None:
                    issues.append("completed_missing_score")

            ident = _staff_identity(eff_uid, eff_name, eff_email, eff_role)
            items.append({
                "record_id": iv.id,
                "entity_ref": f"{cname} | {jtitle} (R{iv.round_number})",
                **ident,
                "status": res_val,
                "created_at": _iso(iv.created_at),
                "updated_at": _iso(iv.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "candidate_name": cname,
                    "job_title": jtitle,
                    "round_number": iv.round_number,
                    "round_type": _enum_str(iv.round_type),
                    "result": res_val,
                    "score": iv.score,
                    "has_feedback": not _is_empty(iv.feedback),
                },
                "full_record": {
                    "id": iv.id,
                    "mapping_id": iv.mapping_id,
                    "candidate_id": iv.candidate_id,
                    "candidate_name": cname,
                    "job_role_id": iv.job_role_id,
                    "job_title": jtitle,
                    "round_number": iv.round_number,
                    "round_type": _enum_str(iv.round_type),
                    "mode": _enum_str(iv.mode),
                    "scheduled_at": _iso(iv.scheduled_at),
                    "conducted_at": _iso(iv.conducted_at),
                    "interviewer_id": iv.interviewer_id,
                    "interviewer_name": iv.interviewer_name or iu_name,
                    "scheduled_by_id": iv.scheduled_by_id,
                    "scheduled_by_name": su_name,
                    "result": res_val,
                    "score": iv.score,
                    "feedback": iv.feedback,
                    "feedback_json": iv.feedback_json,
                    "created_at": _iso(iv.created_at),
                    "updated_at": _iso(iv.updated_at),
                },
            })

    elif module == "placement_offers":
        u = aliased(User)
        conds = [PlacementOffer.is_deleted == False]
        if record_id is not None:
            conds.append(PlacementOffer.id == record_id)
        if candidate_id is not None:
            conds.append(PlacementOffer.candidate_id == candidate_id)
        if staff_id is not None:
            conds.append(PlacementOffer.offered_by_id == staff_id)
        _apply_status_filter(conds, PlacementOffer.candidate_response, status_values)
        if search_pat:
            conds.append(or_(Candidate.name.ilike(search_pat), JobRole.title.ilike(search_pat)))
        _apply_date_bounds(conds, PlacementOffer.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(PlacementOffer, Candidate.name, JobRole.title, Company.name, u.full_name, u.email, u.role)
            .join(Candidate, Candidate.id == PlacementOffer.candidate_id)
            .join(JobRole, JobRole.id == PlacementOffer.job_role_id)
            .join(Company, Company.id == JobRole.company_id)
            .outerjoin(u, u.id == PlacementOffer.offered_by_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(PlacementOffer.id))
                .join(Candidate, Candidate.id == PlacementOffer.candidate_id)
                .join(JobRole, JobRole.id == PlacementOffer.job_role_id)
                .join(Company, Company.id == JobRole.company_id)
                .outerjoin(u, u.id == PlacementOffer.offered_by_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(PlacementOffer.id.desc()).limit(max_rows))).all()

        for o, cname, jtitle, comp_name, uname, uemail, urole in rows:
            issues = []
            resp_val = _enum_str(o.candidate_response)
            join_val = _enum_str(o.joining_status)
            if o.offered_by_id is None:
                issues.append("missing_offered_by")
            if o.offered_ctc is None or o.offered_ctc <= 0:
                issues.append("missing_or_invalid_ctc")
            _check_field_value(issues, "offered_designation", o.offered_designation)
            if o.offer_date is None:
                issues.append("missing_offer_date")
            if resp_val == "accepted" and o.joining_date is None:
                issues.append("accepted_missing_joining_date")
            if resp_val == "rejected" and _is_empty(o.rejection_reason):
                issues.append("rejected_missing_reason")
            if join_val == "joined" and o.actual_joining_date is None:
                issues.append("joined_missing_actual_date")

            ident = _staff_identity(o.offered_by_id, uname, uemail, urole)
            items.append({
                "record_id": o.id,
                "entity_ref": f"{cname} -> {jtitle} ({comp_name})",
                **ident,
                "status": resp_val,
                "created_at": _iso(o.created_at),
                "updated_at": _iso(o.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "candidate_name": cname,
                    "job_title": jtitle,
                    "company_name": comp_name,
                    "offered_ctc": o.offered_ctc,
                    "candidate_response": resp_val,
                    "joining_status": join_val,
                },
                "full_record": {
                    "id": o.id,
                    "mapping_id": o.mapping_id,
                    "candidate_id": o.candidate_id,
                    "candidate_name": cname,
                    "job_role_id": o.job_role_id,
                    "job_title": jtitle,
                    "company_name": comp_name,
                    "offered_by_id": o.offered_by_id,
                    "offered_by_name": uname,
                    "offered_by_email": uemail,
                    "offered_ctc": o.offered_ctc,
                    "offered_designation": o.offered_designation,
                    "work_location": o.work_location,
                    "offer_date": _iso(o.offer_date),
                    "joining_date": _iso(o.joining_date),
                    "actual_joining_date": _iso(o.actual_joining_date),
                    "candidate_response": resp_val,
                    "joining_status": join_val,
                    "rejection_reason": o.rejection_reason,
                    "created_at": _iso(o.created_at),
                    "updated_at": _iso(o.updated_at),
                },
            })

    elif module == "dsr_entries":
        u = aliased(User)
        rev = aliased(User)
        conds = [DSREntry.is_deleted == False]
        if record_id is not None:
            conds.append(DSREntry.id == record_id)
        if staff_id is not None:
            conds.append(DSREntry.user_id == staff_id)
        _apply_status_filter(conds, DSREntry.status, status_values)
        _apply_date_bounds(conds, DSREntry.report_date, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(DSREntry, u.full_name, u.email, u.role, rev.full_name)
            .outerjoin(u, u.id == DSREntry.user_id)
            .outerjoin(rev, rev.id == DSREntry.reviewed_by)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(DSREntry.id))
                .outerjoin(u, u.id == DSREntry.user_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(DSREntry.report_date.desc(), DSREntry.id.desc()).limit(max_rows))).all()

        for dsr, uname, uemail, urole, rev_name in rows:
            issues = []
            st_val = _enum_str(dsr.status)
            line_items = dsr.items if isinstance(dsr.items, list) else []
            if st_val == "draft":
                issues.append("unsubmitted_draft")
            if st_val == "rejected" and _is_empty(dsr.admin_notes):
                issues.append("rejected_missing_admin_notes")
            if not dsr.is_leave:
                if len(line_items) == 0:
                    issues.append("empty_work_items")
                else:
                    total_hours = 0.0
                    bad_desc = False
                    bad_hours = False
                    for li in line_items:
                        if not isinstance(li, dict):
                            continue
                        hrs = li.get("hours")
                        try:
                            h_val = float(hrs) if hrs is not None else 0.0
                        except (TypeError, ValueError):
                            h_val = 0.0
                        if h_val <= 0:
                            bad_hours = True
                        total_hours += h_val
                        if _is_empty(li.get("description")) or _is_placeholder(li.get("description")):
                            bad_desc = True
                    if bad_desc:
                        issues.append("item_missing_or_placeholder_description")
                    if bad_hours:
                        issues.append("item_zero_or_invalid_hours")
                    if total_hours <= 0:
                        issues.append("zero_total_hours")
            elif _is_empty(dsr.leave_type):
                issues.append("leave_missing_type")

            ident = _staff_identity(dsr.user_id, uname, uemail, urole)
            items.append({
                "record_id": dsr.id,
                "entity_ref": f"DSR {dsr.report_date} ({uname or dsr.user_id})",
                **ident,
                "status": st_val,
                "created_at": _iso(dsr.created_at),
                "updated_at": _iso(dsr.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "report_date": _iso(dsr.report_date),
                    "status": st_val,
                    "is_leave": dsr.is_leave,
                    "item_count": len(line_items),
                    "submitted_at": _iso(dsr.submitted_at),
                    "reviewed_by_name": rev_name,
                },
                "full_record": {
                    "id": dsr.id,
                    "user_id": dsr.user_id,
                    "user_name": uname,
                    "user_email": uemail,
                    "report_date": _iso(dsr.report_date),
                    "status": st_val,
                    "is_leave": dsr.is_leave,
                    "leave_type": dsr.leave_type,
                    "is_previous_day_submission": dsr.is_previous_day_submission,
                    "submitted_at": _iso(dsr.submitted_at),
                    "reviewed_by": dsr.reviewed_by,
                    "reviewed_by_name": rev_name,
                    "reviewed_at": _iso(dsr.reviewed_at),
                    "admin_notes": dsr.admin_notes,
                    "items": line_items,
                    "created_at": _iso(dsr.created_at),
                    "updated_at": _iso(dsr.updated_at),
                },
            })

    elif module == "dsr_activities":
        u_leg = aliased(User)
        u_own = aliased(User)
        conds = [DSRActivity.is_deleted == False]
        if record_id is not None:
            conds.append(DSRActivity.id == record_id)
        if staff_id is not None:
            conds.append(or_(DSRActivity.assigned_to == staff_id, DSRProject.owner_id == staff_id))
        _apply_status_filter(conds, DSRActivity.status, status_values)
        if search_pat:
            conds.append(or_(DSRActivity.name.ilike(search_pat), DSRProject.name.ilike(search_pat)))
        _apply_date_bounds(conds, DSRActivity.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(
            staff_terms,
            user_alias=u_leg,
            free_text_cols=(u_own.full_name, u_own.email),
        )
        if sf is not None:
            conds.append(sf)

        base = (
            select(
                DSRActivity, DSRProject.name, DSRProject.owner_id,
                u_leg.full_name, u_leg.email, u_leg.role,
                u_own.full_name, u_own.email, u_own.role,
            )
            .join(DSRProject, DSRProject.id == DSRActivity.project_id)
            .outerjoin(u_leg, u_leg.id == DSRActivity.assigned_to)
            .outerjoin(u_own, u_own.id == DSRProject.owner_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(DSRActivity.id))
                .join(DSRProject, DSRProject.id == DSRActivity.project_id)
                .outerjoin(u_leg, u_leg.id == DSRActivity.assigned_to)
                .outerjoin(u_own, u_own.id == DSRProject.owner_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(DSRActivity.id.desc()).limit(max_rows))).all()
        assignee_map = await _fetch_dsr_activity_assignees(db, [r[0].id for r in rows])

        for act, pname, p_oid, lu_name, lu_email, lu_role, ou_name, ou_email, ou_role in rows:
            issues = []
            st_val = _enum_str(act.status)
            m2m_users = assignee_map.get(act.id, [])
            if not m2m_users and act.assigned_to is None:
                issues.append("unassigned_activity")
            if act.start_date is None:
                issues.append("missing_start_date")
            if act.end_date is None:
                issues.append("missing_end_date")
            if act.estimated_hours is None or act.estimated_hours <= 0:
                issues.append("missing_estimated_hours")
            if _is_empty(act.description):
                issues.append("missing_description")

            if m2m_users:
                first_u = m2m_users[0]
                ident = _staff_identity(first_u["id"], first_u["full_name"], first_u["email"], first_u["role"])
            elif act.assigned_to is not None:
                ident = _staff_identity(act.assigned_to, lu_name, lu_email, lu_role)
            else:
                ident = _staff_identity(p_oid, ou_name, ou_email, ou_role)

            items.append({
                "record_id": act.id,
                "entity_ref": f"{act.name} ({pname})",
                **ident,
                "status": st_val,
                "created_at": _iso(act.created_at),
                "updated_at": _iso(act.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "name": act.name,
                    "project_name": pname,
                    "status": st_val,
                    "estimated_hours": act.estimated_hours,
                    "total_actual_hours": act.total_actual_hours,
                    "assignee_count": len(m2m_users),
                },
                "full_record": {
                    "id": act.id,
                    "project_id": act.project_id,
                    "project_name": pname,
                    "name": act.name,
                    "description": act.description,
                    "status": st_val,
                    "assigned_users": m2m_users,
                    "project_owner_id": p_oid,
                    "project_owner_name": ou_name,
                    "start_date": _iso(act.start_date),
                    "end_date": _iso(act.end_date),
                    "estimated_hours": act.estimated_hours,
                    "total_actual_hours": act.total_actual_hours,
                    "created_at": _iso(act.created_at),
                    "updated_at": _iso(act.updated_at),
                },
            })

    elif module == "crm_leads":
        u = aliased(User)
        conds = [Lead.is_deleted == False]
        if record_id is not None:
            conds.append(Lead.id == record_id)
        if staff_id is not None:
            conds.append(Lead.assigned_to == staff_id)
        _apply_status_filter(conds, Lead.lead_status, status_values)
        if search_pat:
            conds.append(or_(Lead.title.ilike(search_pat), Company.name.ilike(search_pat)))
        _apply_date_bounds(conds, Lead.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(Lead, Company.name, u.full_name, u.email, u.role)
            .outerjoin(Company, Company.id == Lead.company_id)
            .outerjoin(u, u.id == Lead.assigned_to)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(Lead.id))
                .outerjoin(Company, Company.id == Lead.company_id)
                .outerjoin(u, u.id == Lead.assigned_to)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(Lead.id.desc()).limit(max_rows))).all()

        for ld, comp_name, uname, uemail, urole in rows:
            issues = []
            st_val = _enum_str(ld.lead_status)
            if ld.company_id is None:
                issues.append("missing_company")
            if ld.contact_id is None:
                issues.append("missing_contact")
            if ld.estimated_value is None and st_val in ("qualified", "contacted"):
                issues.append("missing_estimated_value")
            if ld.expected_close_date is None and st_val in ("qualified",):
                issues.append("missing_expected_close_date")
            if st_val == "lost" and _is_empty(ld.lost_reason):
                issues.append("lost_missing_reason")

            ident = _staff_identity(ld.assigned_to, uname, uemail, urole)
            items.append({
                "record_id": ld.id,
                "entity_ref": f"Lead #{ld.id} ({ld.title})",
                **ident,
                "status": st_val,
                "created_at": _iso(ld.created_at),
                "updated_at": _iso(ld.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "title": ld.title,
                    "company_name": comp_name,
                    "status": st_val,
                    "lead_source": _enum_str(ld.lead_source),
                    "estimated_value": float(ld.estimated_value) if ld.estimated_value is not None else None,
                },
                "full_record": {
                    "id": ld.id,
                    "title": ld.title,
                    "company_id": ld.company_id,
                    "company_name": comp_name,
                    "contact_id": ld.contact_id,
                    "assigned_to": ld.assigned_to,
                    "assigned_to_name": uname,
                    "assigned_to_email": uemail,
                    "lead_source": _enum_str(ld.lead_source),
                    "lead_status": st_val,
                    "lead_score": ld.lead_score,
                    "estimated_value": float(ld.estimated_value) if ld.estimated_value is not None else None,
                    "expected_close_date": _iso(ld.expected_close_date),
                    "lost_reason": ld.lost_reason,
                    "qualification_notes": ld.qualification_notes,
                    "created_at": _iso(ld.created_at),
                    "updated_at": _iso(ld.updated_at),
                },
            })

    elif module == "crm_deals":
        u = aliased(User)
        conds = [Deal.is_deleted == False]
        if record_id is not None:
            conds.append(Deal.id == record_id)
        if staff_id is not None:
            conds.append(Deal.assigned_to == staff_id)
        _apply_status_filter(conds, Deal.deal_stage, status_values)
        if search_pat:
            conds.append(or_(Deal.title.ilike(search_pat), Company.name.ilike(search_pat)))
        _apply_date_bounds(conds, Deal.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(Deal, Company.name, u.full_name, u.email, u.role)
            .outerjoin(Company, Company.id == Deal.company_id)
            .outerjoin(u, u.id == Deal.assigned_to)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(Deal.id))
                .outerjoin(Company, Company.id == Deal.company_id)
                .outerjoin(u, u.id == Deal.assigned_to)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(Deal.id.desc()).limit(max_rows))).all()

        for dl, comp_name, uname, uemail, urole in rows:
            issues = []
            st_val = _enum_str(dl.deal_stage)
            if dl.company_id is None:
                issues.append("missing_company")
            if dl.contact_id is None:
                issues.append("missing_contact")
            if st_val == "closed_lost" and _is_empty(dl.lost_reason):
                issues.append("lost_missing_reason")
            if st_val == "closed_won" and dl.actual_close_date is None:
                issues.append("won_missing_actual_close_date")
            if st_val not in ("closed_won", "closed_lost") and _is_empty(dl.next_action):
                issues.append("open_deal_missing_next_action")

            ident = _staff_identity(dl.assigned_to, uname, uemail, urole)
            items.append({
                "record_id": dl.id,
                "entity_ref": f"Deal #{dl.id} ({dl.title})",
                **ident,
                "status": st_val,
                "created_at": _iso(dl.created_at),
                "updated_at": _iso(dl.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "title": dl.title,
                    "company_name": comp_name,
                    "deal_stage": st_val,
                    "deal_value": float(dl.deal_value) if dl.deal_value is not None else None,
                    "expected_close_date": _iso(dl.expected_close_date),
                },
                "full_record": {
                    "id": dl.id,
                    "title": dl.title,
                    "company_id": dl.company_id,
                    "company_name": comp_name,
                    "contact_id": dl.contact_id,
                    "assigned_to": dl.assigned_to,
                    "assigned_to_name": uname,
                    "assigned_to_email": uemail,
                    "deal_stage": st_val,
                    "deal_type": _enum_str(dl.deal_type),
                    "deal_value": float(dl.deal_value) if dl.deal_value is not None else None,
                    "currency": dl.currency,
                    "win_probability": dl.win_probability,
                    "expected_close_date": _iso(dl.expected_close_date),
                    "actual_close_date": _iso(dl.actual_close_date),
                    "lost_reason": dl.lost_reason,
                    "next_action": dl.next_action,
                    "created_at": _iso(dl.created_at),
                    "updated_at": _iso(dl.updated_at),
                },
            })

    elif module == "crm_tasks":
        u_asg = aliased(User)
        u_crt = aliased(User)
        conds = [CRMTask.is_deleted == False]
        if record_id is not None:
            conds.append(CRMTask.id == record_id)
        if staff_id is not None:
            conds.append(CRMTask.assigned_to == staff_id)
        _apply_status_filter(conds, CRMTask.status, status_values)
        if search_pat:
            conds.append(CRMTask.title.ilike(search_pat))
        _apply_date_bounds(conds, CRMTask.due_date, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u_asg)
        if sf is not None:
            conds.append(sf)

        base = (
            select(CRMTask, u_asg.full_name, u_asg.email, u_asg.role, u_crt.full_name)
            .outerjoin(u_asg, u_asg.id == CRMTask.assigned_to)
            .outerjoin(u_crt, u_crt.id == CRMTask.created_by)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(CRMTask.id))
                .outerjoin(u_asg, u_asg.id == CRMTask.assigned_to)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(CRMTask.due_date.desc(), CRMTask.id.desc()).limit(max_rows))).all()

        for tk, uname, uemail, urole, crt_name in rows:
            issues = []
            st_val = _enum_str(tk.status)
            due_naive = _to_naive_utc(tk.due_date)
            if st_val in ("pending", "in_progress") and due_naive and due_naive < now_naive_utc:
                issues.append("overdue_open_task")
            if st_val == "completed" and _is_empty(tk.outcome):
                issues.append("completed_missing_outcome")
            if tk.related_to_type is None or tk.related_to_id is None:
                issues.append("missing_related_entity")

            ident = _staff_identity(tk.assigned_to, uname, uemail, urole)
            items.append({
                "record_id": tk.id,
                "entity_ref": f"Task #{tk.id} ({tk.title})",
                **ident,
                "status": st_val,
                "created_at": _iso(tk.created_at),
                "updated_at": _iso(tk.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "title": tk.title,
                    "task_type": _enum_str(tk.task_type),
                    "priority": _enum_str(tk.priority),
                    "status": st_val,
                    "due_date": _iso(tk.due_date),
                    "created_by_name": crt_name,
                },
                "full_record": {
                    "id": tk.id,
                    "title": tk.title,
                    "description": tk.description,
                    "task_type": _enum_str(tk.task_type),
                    "priority": _enum_str(tk.priority),
                    "status": st_val,
                    "assigned_to": tk.assigned_to,
                    "assigned_to_name": uname,
                    "assigned_to_email": uemail,
                    "created_by": tk.created_by,
                    "created_by_name": crt_name,
                    "related_to_type": _enum_str(tk.related_to_type),
                    "related_to_id": tk.related_to_id,
                    "due_date": _iso(tk.due_date),
                    "completed_date": _iso(tk.completed_date),
                    "outcome": tk.outcome,
                    "created_at": _iso(tk.created_at),
                    "updated_at": _iso(tk.updated_at),
                },
            })

    elif module == "tickets":
        u = aliased(User)
        conds = [Ticket.is_deleted == False]
        if record_id is not None:
            conds.append(Ticket.id == record_id)
        if staff_id is not None:
            conds.append(Ticket.user_id == staff_id)
        _apply_status_filter(conds, Ticket.status, status_values)
        if search_pat:
            conds.append(or_(Ticket.ticket_number.ilike(search_pat), Ticket.title.ilike(search_pat)))
        _apply_date_bounds(conds, Ticket.created_at, start_dt, end_dt)
        sf = _staff_filter_clause(staff_terms, user_alias=u)
        if sf is not None:
            conds.append(sf)

        base = (
            select(Ticket, u.full_name, u.email, u.role)
            .outerjoin(u, u.id == Ticket.user_id)
            .where(and_(*conds))
        )
        total = (
            await db.execute(
                select(func.count(Ticket.id))
                .outerjoin(u, u.id == Ticket.user_id)
                .where(and_(*conds))
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(Ticket.id.desc()).limit(max_rows))).all()

        for t, uname, uemail, urole in rows:
            issues = []
            st_val = _enum_str(t.status)
            _check_field_value(issues, "description", t.description)
            created_naive = _to_naive_utc(t.created_at)
            if st_val in ("open", "in_progress") and created_naive and (now_naive_utc - created_naive).days > 7:
                issues.append("stale_open_ticket_over_7d")

            ident = _staff_identity(t.user_id, uname, uemail, urole)
            items.append({
                "record_id": t.id,
                "entity_ref": f"{t.ticket_number} ({t.title})",
                **ident,
                "status": st_val,
                "created_at": _iso(t.created_at),
                "updated_at": _iso(t.updated_at),
                "issues": issues,
                "field_snapshot": {
                    "ticket_number": t.ticket_number,
                    "title": t.title,
                    "status": st_val,
                    "priority": _enum_str(t.priority),
                    "category": _enum_str(t.category),
                },
                "full_record": {
                    "id": t.id,
                    "ticket_number": t.ticket_number,
                    "title": t.title,
                    "description": t.description,
                    "status": st_val,
                    "priority": _enum_str(t.priority),
                    "category": _enum_str(t.category),
                    "created_by_id": t.user_id,
                    "created_by_name": uname,
                    "created_by_email": uemail,
                    "created_at": _iso(t.created_at),
                    "updated_at": _iso(t.updated_at),
                },
            })

    else:
        raise ValueError(f"Unsupported module '{module}'. Valid modules: {', '.join(AUDITABLE_MODULES)}")

    scan_capped = total > len(items)
    return items, total, scan_capped, dyn_checked


# ── Tool 1: Staff / User Lookup ──────────────────────────────────────────────

class ListStaffUsersTool(BaseTool):
    definition = ToolDefinition(
        name="list_staff_users",
        description=(
            "Search and list WinVinaya MIS staff users (id, full_name, username, email, role, emp_type, "
            "is_active) so partial names like 'Rathna', 'Mari', 'Gayathri', or 'Yogasri' can be resolved "
            "to exact user IDs before auditing records."
        ),
        category="hr",
        is_read_only=True,
        allowed_roles=["admin", "manager"],
        parameters={
            "search": ToolParameterSchema(
                type="string",
                description="Optional partial match (or comma-separated names) against full_name, username, or email",
            ),
            "role": ToolParameterSchema(type="string", description="Optional role filter (e.g. 'sourcing', 'trainer', 'counselor', 'placement')"),
            "emp_type": ToolParameterSchema(type="string", description="Optional employment type filter"),
            "is_active": ToolParameterSchema(type="boolean", description="Optional active status filter"),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 50, max 50)", default=50),
            "offset": ToolParameterSchema(type="integer", description="Pagination offset (default 0)", default=0),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        if not _is_privileged(user):
            return ToolResult(
                success=False,
                message="Access denied. Staff directory lookup is restricted to Admin and Manager roles.",
                error="RBAC_DENIED",
            )
        try:
            limit = _cap_limit(params.get("limit"), 50)
            offset = _cap_offset(params.get("offset"))
            terms = _parse_staff_terms(params.get("search"))
            role_filter = params.get("role")
            emp_type_filter = params.get("emp_type")
            is_active = params.get("is_active")

            conds: list[Any] = [User.is_deleted == False]
            sf = _staff_filter_clause(terms, user_alias=User)
            if sf is not None:
                conds.append(sf)
            if role_filter:
                conds.append(func.lower(User.role) == role_filter.strip().lower())
            if emp_type_filter:
                conds.append(func.lower(func.coalesce(User.emp_type, "")) == emp_type_filter.strip().lower())
            if is_active is not None:
                conds.append(User.is_active == bool(is_active))

            total = (await db.execute(select(func.count(User.id)).where(and_(*conds)))).scalar() or 0
            rows = (
                await db.execute(
                    select(User)
                    .where(and_(*conds))
                    .order_by(User.full_name.asc(), User.id.asc())
                    .offset(offset)
                    .limit(limit)
                )
            ).scalars().all()

            users = [
                {
                    "id": u.id,
                    "full_name": u.full_name,
                    "username": u.username,
                    "email": u.email,
                    "role": _enum_str(u.role),
                    "emp_type": u.emp_type,
                    "mobile": u.mobile,
                    "team": u.team,
                    "is_active": u.is_active,
                    "is_verified": u.is_verified,
                    "created_at": _iso(u.created_at),
                }
                for u in rows
            ]

            return ToolResult(
                success=True,
                message=f"Returned {len(users)} of {total} staff user(s).",
                data={
                    "total_count": total,
                    "offset": offset,
                    "limit": limit,
                    "has_more": (offset + len(users)) < total,
                    "users": users,
                },
            )
        except Exception as e:
            logger.exception("Error in list_staff_users")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Tool 2: Universal Module Data Quality & Staff Attribution Audit ──────────

class AuditModuleDataTool(BaseTool):
    definition = ToolDefinition(
        name="audit_module_data",
        description=(
            "Run a comprehensive, full-dataset data quality and staff attribution audit on ANY MIS module. "
            "Computes exact per-staff issue counts (never truncated by the 50-row response cap), checks "
            "missing/placeholder values, attribution FKs, status inconsistencies, and required dynamic_fields "
            "(for screening & counseling), and returns paginated `flagged_records` with exact record IDs and issues."
        ),
        category="hr",
        is_read_only=True,
        allowed_roles=["admin", "manager"],
        parameters={
            "module": ToolParameterSchema(
                type="string",
                description="Module to audit",
                enum=AUDITABLE_MODULES,
            ),
            "staff_name": ToolParameterSchema(
                type="string",
                description="Optional staff name/email filter (supports comma-separated values like 'Rathna, Mari, Gayathri')",
            ),
            "staff_id": ToolParameterSchema(type="integer", description="Optional exact user ID filter"),
            "start_date": ToolParameterSchema(type="string", description="Optional start date (YYYY-MM-DD)"),
            "end_date": ToolParameterSchema(type="string", description="Optional end date (YYYY-MM-DD)"),
            "status": ToolParameterSchema(type="string", description="Optional record status filter"),
            "only_issues": ToolParameterSchema(
                type="boolean",
                description="If true (default), `flagged_records` only includes records with issues. Aggregate summaries always cover all matching records.",
                default=True,
            ),
            "limit": ToolParameterSchema(type="integer", description="Max flagged records per page (default 25, max 50)", default=25),
            "offset": ToolParameterSchema(type="integer", description="Pagination offset for flagged_records (default 0)", default=0),
        },
        required_parameters=["module"],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        if not _is_privileged(user):
            return ToolResult(
                success=False,
                message="Access denied. Data quality audits are restricted to Admin and Manager roles.",
                error="RBAC_DENIED",
            )
        try:
            module = str(params.get("module", "")).strip().lower()
            if module not in AUDITABLE_MODULES:
                return ToolResult(
                    success=False,
                    message=f"Unsupported module '{module}'. Valid modules: {', '.join(AUDITABLE_MODULES)}",
                    error="INVALID_MODULE",
                )

            staff_terms = _parse_staff_terms(params.get("staff_name"))
            staff_id = int(params["staff_id"]) if params.get("staff_id") is not None else None
            start_dt = _parse_date(params.get("start_date"))
            end_dt = _parse_date(params.get("end_date"))
            status_filter = params.get("status")
            only_issues = True if params.get("only_issues") is None else bool(params.get("only_issues"))
            limit = _cap_limit(params.get("limit"), 25)
            offset = _cap_offset(params.get("offset"))

            evaluated, total_matching, scan_capped, dyn_checked = await _query_and_evaluate_module(
                db,
                module=module,
                staff_terms=staff_terms,
                staff_id=staff_id,
                start_dt=start_dt,
                end_dt=end_dt,
                status_filter=status_filter,
                max_rows=MAX_AUDIT_SCAN,
            )

            issue_counts: dict[str, int] = {}
            status_dist: dict[str, int] = {}
            staff_map: dict[Any, dict[str, Any]] = {}
            unattributed = 0
            with_issues_total = 0

            for it in evaluated:
                st = it["status"] or "Unknown"
                status_dist[st] = status_dist.get(st, 0) + 1
                if it["staff_id"] is None:
                    unattributed += 1

                s_key = (it["staff_id"], it["staff_name"], it["staff_email"])
                s_entry = staff_map.setdefault(
                    s_key,
                    {
                        "staff_id": it["staff_id"],
                        "staff_name": it["staff_name"],
                        "staff_email": it["staff_email"],
                        "staff_role": it["staff_role"],
                        "total_records": 0,
                        "clean_records": 0,
                        "records_with_issues": 0,
                        "clean_rate_pct": 0.0,
                        "status_counts": {},
                        "issue_breakdown": {},
                    },
                )
                s_entry["total_records"] += 1
                s_entry["status_counts"][st] = s_entry["status_counts"].get(st, 0) + 1

                if it["issues"]:
                    with_issues_total += 1
                    s_entry["records_with_issues"] += 1
                    for iss in it["issues"]:
                        issue_counts[iss] = issue_counts.get(iss, 0) + 1
                        s_entry["issue_breakdown"][iss] = s_entry["issue_breakdown"].get(iss, 0) + 1
                else:
                    s_entry["clean_records"] += 1

            by_staff = []
            for s_entry in staff_map.values():
                tot = s_entry["total_records"]
                s_entry["clean_rate_pct"] = round((s_entry["clean_records"] / tot) * 100.0, 1) if tot > 0 else 0.0
                by_staff.append(s_entry)
            by_staff.sort(key=lambda x: (x["records_with_issues"], x["total_records"]), reverse=True)

            scanned = len(evaluated)
            clean_total = scanned - with_issues_total
            clean_rate = round((clean_total / scanned) * 100.0, 1) if scanned > 0 else 100.0

            filtered_for_page = [it for it in evaluated if it["issues"]] if only_issues else evaluated
            page_items = filtered_for_page[offset: offset + limit]
            flagged_records = [
                {
                    "record_id": it["record_id"],
                    "entity_ref": it["entity_ref"],
                    "staff_id": it["staff_id"],
                    "staff_name": it["staff_name"],
                    "staff_email": it["staff_email"],
                    "status": it["status"],
                    "created_at": it["created_at"],
                    "updated_at": it["updated_at"],
                    "issues": it["issues"],
                    "field_snapshot": it["field_snapshot"],
                }
                for it in page_items
            ]

            return ToolResult(
                success=True,
                message=(
                    f"Audit for '{module}': scanned {scanned} of {total_matching} record(s); "
                    f"{with_issues_total} with issues ({clean_rate}% clean), "
                    f"{unattributed} unattributed, across {len(by_staff)} staff bucket(s)."
                ),
                data={
                    "module": module,
                    "attribution_field": MODULE_ATTRIBUTION_META[module],
                    "filters_applied": {
                        "staff_name": params.get("staff_name"),
                        "staff_id": staff_id,
                        "start_date": _iso(start_dt),
                        "end_date": _iso(end_dt),
                        "status": status_filter,
                        "only_issues": only_issues,
                    },
                    "dynamic_fields_checked": dyn_checked,
                    "overall_summary": {
                        "total_records": total_matching,
                        "scanned_records": scanned,
                        "scan_capped": scan_capped,
                        "clean_records": clean_total,
                        "records_with_issues": with_issues_total,
                        "clean_rate_pct": clean_rate,
                        "unattributed_records": unattributed,
                        "status_distribution": status_dist,
                        "issue_counts": dict(sorted(issue_counts.items(), key=lambda kv: kv[1], reverse=True)),
                        **(
                            {
                                "missing_by_field": summarize_screening_field_completeness(
                                    [it["field_checks"] for it in evaluated if "field_checks" in it]
                                )
                            }
                            if module == "screening"
                            else {}
                        ),
                    },
                    "by_staff": by_staff,
                    "pagination": {
                        "total_matching_flagged": len(filtered_for_page),
                        "offset": offset,
                        "limit": limit,
                        "has_more": (offset + len(flagged_records)) < len(filtered_for_page),
                    },
                    "flagged_records": flagged_records,
                },
            )
        except Exception as e:
            logger.exception("Error in audit_module_data")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Tool 3: Universal Record-Level Inspector ─────────────────────────────────

class ListModuleRecordsTool(BaseTool):
    definition = ToolDefinition(
        name="list_module_records",
        description=(
            "List full, attributed records from ANY MIS module with filtering by staff_name (partial or "
            "comma-separated), staff_id, record_id, candidate_id, status, date range, or search term. "
            "Includes all attribution fields (e.g. screened_by_name/email, counselor_name, mapped_by_name) "
            "plus complete JSON payloads and detected issues per record."
        ),
        category="hr",
        is_read_only=True,
        allowed_roles=["admin", "manager"],
        parameters={
            "module": ToolParameterSchema(
                type="string",
                description="Module to inspect",
                enum=AUDITABLE_MODULES,
            ),
            "staff_name": ToolParameterSchema(
                type="string",
                description="Optional staff name/email filter (supports comma-separated values)",
            ),
            "staff_id": ToolParameterSchema(type="integer", description="Optional exact user ID filter"),
            "record_id": ToolParameterSchema(type="integer", description="Optional exact record ID filter"),
            "candidate_id": ToolParameterSchema(type="integer", description="Optional candidate ID filter (for candidate-linked modules)"),
            "status": ToolParameterSchema(
                type="string",
                description="Optional status filter (supports comma-separated values like 'Rejected,In Progress')",
            ),
            "start_date": ToolParameterSchema(type="string", description="Optional start date (YYYY-MM-DD)"),
            "end_date": ToolParameterSchema(type="string", description="Optional end date (YYYY-MM-DD)"),
            "search": ToolParameterSchema(type="string", description="Optional text search (candidate, batch, job title, company, etc.)"),
            "field_filter_path": ToolParameterSchema(
                type="string",
                description="Optional dot-path field filter (e.g. 'others.reason', 'others.comments', 'lost_reason')",
            ),
            "field_filter_value": ToolParameterSchema(
                type="string",
                description="Value to match for field_filter_path (comma-separated exact matches, prefix '~' for substring, or '__EMPTY__' / '__NON_EMPTY__')",
            ),
            "limit": ToolParameterSchema(type="integer", description="Max records (default 25, max 50)", default=25),
            "offset": ToolParameterSchema(type="integer", description="Pagination offset (default 0)", default=0),
        },
        required_parameters=["module"],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        if not _is_privileged(user):
            return ToolResult(
                success=False,
                message="Access denied. Record-level module inspection is restricted to Admin and Manager roles.",
                error="RBAC_DENIED",
            )
        try:
            module = str(params.get("module", "")).strip().lower()
            if module not in AUDITABLE_MODULES:
                return ToolResult(
                    success=False,
                    message=f"Unsupported module '{module}'. Valid modules: {', '.join(AUDITABLE_MODULES)}",
                    error="INVALID_MODULE",
                )

            limit = _cap_limit(params.get("limit"), 25)
            offset = _cap_offset(params.get("offset"))
            field_filter_path = (params.get("field_filter_path") or "").strip() or None
            field_filter_value = params.get("field_filter_value")
            fetch_window = MAX_AUDIT_SCAN if field_filter_path else min(MAX_AUDIT_SCAN, offset + limit)

            evaluated, total_matching, _, _ = await _query_and_evaluate_module(
                db,
                module=module,
                staff_terms=_parse_staff_terms(params.get("staff_name")),
                staff_id=int(params["staff_id"]) if params.get("staff_id") is not None else None,
                start_dt=_parse_date(params.get("start_date")),
                end_dt=_parse_date(params.get("end_date")),
                status_filter=params.get("status"),
                search=params.get("search"),
                record_id=int(params["record_id"]) if params.get("record_id") is not None else None,
                candidate_id=int(params["candidate_id"]) if params.get("candidate_id") is not None else None,
                max_rows=fetch_window,
            )

            if field_filter_path:
                evaluated = [
                    it for it in evaluated
                    if _matches_field_filter(it["full_record"], field_filter_path, field_filter_value)
                ]
                total_matching = len(evaluated)

            page = evaluated[offset: offset + limit]
            records = [
                {
                    **it["full_record"],
                    "audit_issues": it["issues"],
                }
                for it in page
            ]

            return ToolResult(
                success=True,
                message=f"Returned {len(records)} of {total_matching} '{module}' record(s) (offset={offset}).",
                data={
                    "module": module,
                    "attribution_field": MODULE_ATTRIBUTION_META[module],
                    "total_count": total_matching,
                    "offset": offset,
                    "limit": limit,
                    "has_more": (offset + len(records)) < total_matching,
                    "records": records,
                },
            )
        except Exception as e:
            logger.exception("Error in list_module_records")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Tool 4: Activity & Edit Audit Trail ──────────────────────────────────────

class GetActivityAuditLogsTool(BaseTool):
    definition = ToolDefinition(
        name="get_activity_audit_logs",
        description=(
            "Query system `activity_logs` (who created/updated/deleted what with before/after `changes` JSON) "
            "or `crm_activity_logs` (who changed CRM companies/contacts/leads/deals/tasks and sent messages). "
            "Filter by staff_name, user_id, resource_type, resource_id, action_type, and date range."
        ),
        category="hr",
        is_read_only=True,
        allowed_roles=["admin", "manager"],
        parameters={
            "source": ToolParameterSchema(
                type="string",
                description="Log source: 'system' (activity_logs) or 'crm' (crm_activity_logs)",
                enum=["system", "crm"],
                default="system",
            ),
            "staff_name": ToolParameterSchema(
                type="string",
                description="Optional staff name/email filter (supports comma-separated values)",
            ),
            "user_id": ToolParameterSchema(type="integer", description="Optional exact user ID filter"),
            "resource_type": ToolParameterSchema(
                type="string",
                description="Optional resource/entity type filter (e.g. 'screening', 'candidate', 'lead', 'deal', 'training')",
            ),
            "resource_id": ToolParameterSchema(type="integer", description="Optional exact resource/entity ID filter"),
            "action_type": ToolParameterSchema(
                type="string",
                description="Optional action/activity type filter (e.g. 'create', 'update', 'delete', 'status_changed')",
            ),
            "start_date": ToolParameterSchema(type="string", description="Optional start date (YYYY-MM-DD)"),
            "end_date": ToolParameterSchema(type="string", description="Optional end date (YYYY-MM-DD)"),
            "limit": ToolParameterSchema(type="integer", description="Max log entries (default 25, max 50)", default=25),
            "offset": ToolParameterSchema(type="integer", description="Pagination offset (default 0)", default=0),
        },
        required_parameters=[],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        if not _is_privileged(user):
            return ToolResult(
                success=False,
                message="Access denied. Activity audit logs are restricted to Admin and Manager roles.",
                error="RBAC_DENIED",
            )
        try:
            source = str(params.get("source") or "system").strip().lower()
            staff_terms = _parse_staff_terms(params.get("staff_name"))
            uid_filter = int(params["user_id"]) if params.get("user_id") is not None else None
            res_type = params.get("resource_type")
            res_id = int(params["resource_id"]) if params.get("resource_id") is not None else None
            act_type = params.get("action_type")
            start_dt = _parse_date(params.get("start_date"))
            end_dt = _parse_date(params.get("end_date"))
            limit = _cap_limit(params.get("limit"), 25)
            offset = _cap_offset(params.get("offset"))

            u = aliased(User)

            if source == "crm":
                conds: list[Any] = [CRMActivityLog.is_deleted == False]
                if uid_filter is not None:
                    conds.append(CRMActivityLog.performed_by == uid_filter)
                if res_type:
                    conds.append(func.lower(CRMActivityLog.entity_type) == res_type.strip().lower())
                if res_id is not None:
                    conds.append(CRMActivityLog.entity_id == res_id)
                if act_type:
                    conds.append(func.lower(CRMActivityLog.activity_type) == act_type.strip().lower())
                _apply_date_bounds(conds, CRMActivityLog.created_at, start_dt, end_dt)
                sf = _staff_filter_clause(staff_terms, user_alias=u)
                if sf is not None:
                    conds.append(sf)

                total = (
                    await db.execute(
                        select(func.count(CRMActivityLog.id))
                        .outerjoin(u, u.id == CRMActivityLog.performed_by)
                        .where(and_(*conds))
                    )
                ).scalar() or 0

                agg_rows = (
                    await db.execute(
                        select(
                            CRMActivityLog.performed_by,
                            u.full_name,
                            u.email,
                            func.count(CRMActivityLog.id),
                        )
                        .outerjoin(u, u.id == CRMActivityLog.performed_by)
                        .where(and_(*conds))
                        .group_by(CRMActivityLog.performed_by, u.full_name, u.email)
                        .order_by(func.count(CRMActivityLog.id).desc())
                        .limit(MAX_ROWS)
                    )
                ).all()
                summary_by_staff = [
                    {
                        "user_id": r_uid,
                        "staff_name": r_name or ("System/Unknown" if r_uid is None else f"User #{r_uid}"),
                        "staff_email": r_email,
                        "action_count": cnt,
                    }
                    for r_uid, r_name, r_email, cnt in agg_rows
                ]

                rows = (
                    await db.execute(
                        select(CRMActivityLog, u.full_name, u.email)
                        .outerjoin(u, u.id == CRMActivityLog.performed_by)
                        .where(and_(*conds))
                        .order_by(CRMActivityLog.created_at.desc(), CRMActivityLog.id.desc())
                        .offset(offset)
                        .limit(limit)
                    )
                ).all()

                logs = [
                    {
                        "id": lg.id,
                        "user_id": lg.performed_by,
                        "staff_name": uname,
                        "staff_email": uemail,
                        "entity_type": _enum_str(lg.entity_type),
                        "entity_id": lg.entity_id,
                        "activity_type": _enum_str(lg.activity_type),
                        "summary": lg.summary,
                        "details": lg.details,
                        "extra_data": lg.extra_data,
                        "created_at": _iso(lg.created_at),
                    }
                    for lg, uname, uemail in rows
                ]
            elif source == "system":
                conds = [ActivityLog.is_deleted == False]
                if uid_filter is not None:
                    conds.append(ActivityLog.user_id == uid_filter)
                if res_type:
                    rt_pat = f"%{res_type.strip()}%"
                    conds.append(
                        or_(
                            ActivityLog.resource_type.ilike(rt_pat),
                            ActivityLog.endpoint.ilike(rt_pat),
                        )
                    )
                if res_id is not None:
                    conds.append(ActivityLog.resource_id == res_id)
                if act_type:
                    conds.append(func.lower(ActivityLog.action_type) == act_type.strip().lower())
                _apply_date_bounds(conds, ActivityLog.created_at, start_dt, end_dt)
                sf = _staff_filter_clause(staff_terms, user_alias=u)
                if sf is not None:
                    conds.append(sf)

                total = (
                    await db.execute(
                        select(func.count(ActivityLog.id))
                        .outerjoin(u, u.id == ActivityLog.user_id)
                        .where(and_(*conds))
                    )
                ).scalar() or 0

                agg_rows = (
                    await db.execute(
                        select(
                            ActivityLog.user_id,
                            u.full_name,
                            u.email,
                            func.count(ActivityLog.id),
                        )
                        .outerjoin(u, u.id == ActivityLog.user_id)
                        .where(and_(*conds))
                        .group_by(ActivityLog.user_id, u.full_name, u.email)
                        .order_by(func.count(ActivityLog.id).desc())
                        .limit(MAX_ROWS)
                    )
                ).all()
                summary_by_staff = [
                    {
                        "user_id": r_uid,
                        "staff_name": r_name or ("System/Unknown" if r_uid is None else f"User #{r_uid}"),
                        "staff_email": r_email,
                        "action_count": cnt,
                    }
                    for r_uid, r_name, r_email, cnt in agg_rows
                ]

                rows = (
                    await db.execute(
                        select(ActivityLog, u.full_name, u.email)
                        .outerjoin(u, u.id == ActivityLog.user_id)
                        .where(and_(*conds))
                        .order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc())
                        .offset(offset)
                        .limit(limit)
                    )
                ).all()

                logs = [
                    {
                        "id": lg.id,
                        "user_id": lg.user_id,
                        "staff_name": uname,
                        "staff_email": uemail,
                        "action_type": _enum_str(lg.action_type),
                        "method": lg.method,
                        "endpoint": lg.endpoint,
                        "resource_type": lg.resource_type,
                        "resource_id": lg.resource_id,
                        "status_code": lg.status_code,
                        "changes": lg.changes,
                        "created_at": _iso(lg.created_at),
                    }
                    for lg, uname, uemail in rows
                ]
            else:
                return ToolResult(
                    success=False,
                    message=f"Unsupported source '{source}'. Use 'system' or 'crm'.",
                    error="INVALID_SOURCE",
                )

            return ToolResult(
                success=True,
                message=f"Returned {len(logs)} of {total} '{source}' audit log entry(ies).",
                data={
                    "source": source,
                    "total_count": total,
                    "offset": offset,
                    "limit": limit,
                    "has_more": (offset + len(logs)) < total,
                    "summary_by_staff": summary_by_staff,
                    "logs": logs,
                },
            )
        except Exception as e:
            logger.exception("Error in get_activity_audit_logs")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Tool 5: Full-Dataset Field & Reason Aggregation ──────────────────────────

class AggregateModuleFieldTool(BaseTool):
    definition = ToolDefinition(
        name="aggregate_module_field",
        description=(
            "Compute exact full-dataset counts and staff cross-tabulations for ANY field or nested JSON key "
            "across ALL 20 MIS modules (up to 25,000 records in a single call, never capped at 50 rows). "
            "Ideal for analyzing all 998+ Rejected screening records by `group_by='others.reason'` "
            "(Reason / Classification), spotting blank reasons, comparing reasons vs comments via "
            "`completeness_matrix`, discovering available JSON keys, and sampling specific groups."
        ),
        category="hr",
        is_read_only=True,
        allowed_roles=["admin", "manager"],
        parameters={
            "module": ToolParameterSchema(
                type="string",
                description="Module to aggregate",
                enum=AUDITABLE_MODULES,
            ),
            "group_by": ToolParameterSchema(
                type="string",
                description="Dot-path to group by (e.g. 'others.reason', 'others.sub_status', 'status', 'lost_reason', 'dropout_remark', 'lead_source')",
            ),
            "cross_tab_by": ToolParameterSchema(
                type="string",
                description="Secondary grouping: 'staff' (default, responsible staff like screened_by), 'assigned_to', 'status', 'none', or any dot-path field",
                default="staff",
            ),
            "staff_name": ToolParameterSchema(
                type="string",
                description="Optional staff name/email filter (supports comma-separated values)",
            ),
            "staff_id": ToolParameterSchema(type="integer", description="Optional exact user ID filter"),
            "status": ToolParameterSchema(
                type="string",
                description="Optional status filter (supports comma-separated values, e.g. 'Rejected')",
            ),
            "start_date": ToolParameterSchema(type="string", description="Optional start date (YYYY-MM-DD)"),
            "end_date": ToolParameterSchema(type="string", description="Optional end date (YYYY-MM-DD)"),
            "search": ToolParameterSchema(type="string", description="Optional text search"),
            "field_filter_path": ToolParameterSchema(
                type="string",
                description="Optional dot-path pre-filter before aggregating",
            ),
            "field_filter_value": ToolParameterSchema(
                type="string",
                description="Value for field_filter_path (comma-separated, '~substr', '__EMPTY__', or '__NON_EMPTY__')",
            ),
            "text_field": ToolParameterSchema(
                type="string",
                description="Optional companion text field for completeness_matrix & samples (defaults automatically, e.g. 'others.comments' for screening)",
            ),
            "sample_filter_value": ToolParameterSchema(
                type="string",
                description="Optional filter applied ONLY to `sample_records` (e.g. '__EMPTY__' or 'No Response') without altering full-dataset aggregates",
            ),
            "limit": ToolParameterSchema(type="integer", description="Max sample_records (default 25, max 50)", default=25),
            "offset": ToolParameterSchema(type="integer", description="Pagination offset for sample_records (default 0)", default=0),
        },
        required_parameters=["module", "group_by"],
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        if not _is_privileged(user):
            return ToolResult(
                success=False,
                message="Access denied. Field aggregation is restricted to Admin and Manager roles.",
                error="RBAC_DENIED",
            )
        try:
            module = str(params.get("module", "")).strip().lower()
            if module not in AUDITABLE_MODULES:
                return ToolResult(
                    success=False,
                    message=f"Unsupported module '{module}'. Valid modules: {', '.join(AUDITABLE_MODULES)}",
                    error="INVALID_MODULE",
                )

            group_by = str(params.get("group_by") or "").strip()
            if not group_by:
                return ToolResult(
                    success=False,
                    message="Parameter 'group_by' is required (e.g. 'others.reason' or 'status').",
                    error="MISSING_GROUP_BY",
                )

            cross_tab_by = str(params.get("cross_tab_by") or "staff").strip()
            text_field = (params.get("text_field") or "").strip() or DEFAULT_TEXT_FIELD_BY_MODULE.get(module)
            field_filter_path = (params.get("field_filter_path") or "").strip() or None
            field_filter_value = params.get("field_filter_value")
            sample_filter_value = params.get("sample_filter_value")
            limit = _cap_limit(params.get("limit"), 25)
            offset = _cap_offset(params.get("offset"))
            start_dt = _parse_date(params.get("start_date"))
            end_dt = _parse_date(params.get("end_date"))

            evaluated, total_matching, scan_capped, _ = await _query_and_evaluate_module(
                db,
                module=module,
                staff_terms=_parse_staff_terms(params.get("staff_name")),
                staff_id=int(params["staff_id"]) if params.get("staff_id") is not None else None,
                start_dt=start_dt,
                end_dt=end_dt,
                status_filter=params.get("status"),
                search=params.get("search"),
                max_rows=MAX_AUDIT_SCAN,
            )

            if field_filter_path:
                evaluated = [
                    it for it in evaluated
                    if _matches_field_filter(it["full_record"], field_filter_path, field_filter_value)
                ]
                total_matching = len(evaluated)
                scan_capped = False

            value_counts: dict[str, int] = {}
            cross_map: dict[Any, dict[str, Any]] = {}
            missing_count = 0
            completeness = {
                "both_present": 0,
                "group_present_text_missing": 0,
                "group_missing_text_present": 0,
                "both_missing": 0,
            }
            sample_candidates: list[dict[str, Any]] = []

            for it in evaluated:
                rec = it["full_record"]
                raw_val = _extract_dot_path(rec, group_by)
                g_label, g_missing = _normalize_group_value(raw_val)
                if g_missing:
                    missing_count += 1
                value_counts[g_label] = value_counts.get(g_label, 0) + 1

                text_val = _extract_dot_path(rec, text_field) if text_field else None
                t_missing = _is_empty(text_val)
                if not g_missing and not t_missing:
                    completeness["both_present"] += 1
                elif not g_missing and t_missing:
                    completeness["group_present_text_missing"] += 1
                elif g_missing and not t_missing:
                    completeness["group_missing_text_present"] += 1
                else:
                    completeness["both_missing"] += 1

                ct_low = cross_tab_by.lower()
                if ct_low != "none":
                    if ct_low == "staff":
                        ct_label = it["staff_name"]
                        ct_sid = it["staff_id"]
                        ct_email = it["staff_email"]
                        ct_key = (ct_sid, ct_label, ct_email)
                    elif ct_low == "assigned_to":
                        ct_sid = it.get("assigned_to_id")
                        ct_label = it.get("assigned_to_name") or (
                            "Unassigned (NULL)" if ct_sid is None else f"User #{ct_sid}"
                        )
                        ct_email = it.get("assigned_to_email")
                        ct_key = (ct_sid, ct_label, ct_email)
                    elif ct_low == "status":
                        ct_label = it["status"] or "(Blank / Missing)"
                        ct_sid = None
                        ct_email = None
                        ct_key = (ct_label,)
                    else:
                        ct_val = _extract_dot_path(rec, cross_tab_by)
                        ct_label, _ = _normalize_group_value(ct_val)
                        ct_sid = None
                        ct_email = None
                        ct_key = (ct_label,)

                    c_entry = cross_map.setdefault(
                        ct_key,
                        {
                            "group_label": ct_label,
                            "staff_id": ct_sid,
                            "staff_email": ct_email,
                            "total": 0,
                            "missing_or_blank_count": 0,
                            "value_counts": {},
                        },
                    )
                    c_entry["total"] += 1
                    if g_missing:
                        c_entry["missing_or_blank_count"] += 1
                    c_entry["value_counts"][g_label] = c_entry["value_counts"].get(g_label, 0) + 1

                include_sample = True
                if sample_filter_value is not None:
                    include_sample = _matches_field_filter(rec, group_by, sample_filter_value)
                if include_sample:
                    sample_candidates.append({
                        "record_id": it["record_id"],
                        "entity_ref": it["entity_ref"],
                        "staff_id": it["staff_id"],
                        "staff_name": it["staff_name"],
                        "staff_email": it["staff_email"],
                        "assigned_to_name": it.get("assigned_to_name"),
                        "status": it["status"],
                        "group_value": None if g_missing else g_label,
                        "text_value": None if t_missing else str(text_val).strip(),
                        "created_at": it["created_at"],
                        "updated_at": it["updated_at"],
                    })

            scanned = len(evaluated)
            missing_pct = round((missing_count / scanned) * 100.0, 1) if scanned > 0 else 0.0
            sorted_counts = dict(sorted(value_counts.items(), key=lambda kv: kv[1], reverse=True))

            by_cross_tab = []
            for c_entry in cross_map.values():
                c_entry["value_counts"] = dict(
                    sorted(c_entry["value_counts"].items(), key=lambda kv: kv[1], reverse=True)
                )
                by_cross_tab.append(c_entry)
            by_cross_tab.sort(key=lambda x: x["total"], reverse=True)

            sample_page = sample_candidates[offset: offset + limit]
            json_keys = _discover_json_keys([it["full_record"] for it in evaluated])

            return ToolResult(
                success=True,
                message=(
                    f"Aggregated {scanned} of {total_matching} '{module}' record(s) by '{group_by}': "
                    f"{len(sorted_counts)} distinct value(s), {missing_count} blank/missing ({missing_pct}%)."
                ),
                data={
                    "module": module,
                    "group_by": group_by,
                    "cross_tab_by": cross_tab_by,
                    "text_field": text_field,
                    "attribution_field": MODULE_ATTRIBUTION_META[module],
                    "filters_applied": {
                        "staff_name": params.get("staff_name"),
                        "staff_id": params.get("staff_id"),
                        "status": params.get("status"),
                        "start_date": _iso(start_dt),
                        "end_date": _iso(end_dt),
                        "field_filter_path": field_filter_path,
                        "field_filter_value": field_filter_value,
                        "sample_filter_value": sample_filter_value,
                    },
                    "total_matching_records": total_matching,
                    "scanned_records": scanned,
                    "scan_capped": scan_capped,
                    "missing_or_blank_count": missing_count,
                    "missing_or_blank_pct": missing_pct,
                    "value_counts": sorted_counts,
                    "completeness_matrix": completeness,
                    "available_json_keys": json_keys,
                    "by_cross_tab": by_cross_tab,
                    "pagination": {
                        "total_matching_samples": len(sample_candidates),
                        "offset": offset,
                        "limit": limit,
                        "has_more": (offset + len(sample_page)) < len(sample_candidates),
                    },
                    "sample_records": sample_page,
                },
            )
        except Exception as e:
            logger.exception("Error in aggregate_module_field")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Registration ─────────────────────────────────────────────────────────────

registry.register(ListStaffUsersTool())
registry.register(AuditModuleDataTool())
registry.register(ListModuleRecordsTool())
registry.register(GetActivityAuditLogsTool())
registry.register(AggregateModuleFieldTool())
