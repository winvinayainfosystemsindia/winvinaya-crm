"""
AI Engine — Operational & Business Intelligence Tools
=====================================================

Tools for high-level reporting on DSR, Training, and User Performance.
These tools use strictly aggregated SQL for performance.
"""

from __future__ import annotations

import logging
from datetime import datetime, date, timedelta, timezone
from typing import Any, TYPE_CHECKING

from sqlalchemy import select, func, and_, or_
from app.ai.brain.schemas import ToolDefinition, ToolParameterSchema, ToolResult
from app.ai.mcp.base_tool import BaseTool
from app.ai.mcp.registry import registry
from app.models.candidate_counseling import CandidateCounseling
from app.models.candidate_screening import CandidateScreening
from app.models.dsr_entry import DSREntry, DSRStatus
from app.models.lead import Lead
from app.models.placement_mapping import PlacementMapping
from app.models.training_candidate_allocation import TrainingCandidateAllocation
from app.models.user import User, UserRole

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


# ── User Performance / KPIs ──────────────────────────────────────────────────

class GetUserPerformanceTool(BaseTool):
    """
    Retrieves performance metrics for staff members.
    Includes screening counts and lead assignments.
    """
    definition = ToolDefinition(
        name="get_user_performance",
        description=(
            "Get productivity metrics (screenings, counselings, placement mappings, lead assignments) "
            "for specific staff (by email or name) or all users."
        ),
        category="hr",
        is_read_only=True,
        parameters={
            "email": ToolParameterSchema(type="string", description="Optional: specific user email to filter by"),
            "name": ToolParameterSchema(type="string", description="Optional: partial staff name or username filter"),
            "days": ToolParameterSchema(type="integer", description="Lookback window in days (default 30)", default=30)
        }
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            target_email = params.get("email")
            target_name = params.get("name")
            days = params.get("days", 30)

            # ── RBAC ENFORCEMENT ──────────────────────────────────────────────
            # Only Admin, Manager, or Superuser can view OTHER users' performance.
            # Non-privileged users are silently restricted to their own data.
            privileged = user.is_superuser or user.role in (UserRole.ADMIN, UserRole.MANAGER)
            if not privileged:
                # Non-privileged: force scope to requesting user only
                target_email = user.email
                target_name = None
            # ─────────────────────────────────────────────────────────────────

            # Use IST for business lookback
            now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
            since_date = now_ist - timedelta(days=days)

            user_cond = [User.is_deleted == False]
            if target_email:
                user_cond.append(User.email == target_email)
            if target_name:
                tn = f"%{target_name.strip()}%"
                user_cond.append(or_(User.full_name.ilike(tn), User.username.ilike(tn)))

            # Screening Counts (aggregated)
            scr_res = await db.execute(
                select(CandidateScreening.screened_by_id, func.count(CandidateScreening.id))
                .where(
                    and_(
                        CandidateScreening.created_at >= since_date,
                        CandidateScreening.is_deleted == False,
                        CandidateScreening.screened_by_id.is_not(None),
                    )
                )
                .group_by(CandidateScreening.screened_by_id)
            )
            scr_map = {uid: cnt for uid, cnt in scr_res.all()}

            coun_res = await db.execute(
                select(CandidateCounseling.counselor_id, func.count(CandidateCounseling.id))
                .where(
                    and_(
                        CandidateCounseling.created_at >= since_date,
                        CandidateCounseling.is_deleted == False,
                        CandidateCounseling.counselor_id.is_not(None),
                    )
                )
                .group_by(CandidateCounseling.counselor_id)
            )
            coun_map = {uid: cnt for uid, cnt in coun_res.all()}

            pm_res = await db.execute(
                select(PlacementMapping.mapped_by_id, func.count(PlacementMapping.id))
                .where(
                    and_(
                        PlacementMapping.created_at >= since_date,
                        PlacementMapping.is_deleted == False,
                        PlacementMapping.mapped_by_id.is_not(None),
                    )
                )
                .group_by(PlacementMapping.mapped_by_id)
            )
            pm_map = {uid: cnt for uid, cnt in pm_res.all()}

            lead_res = await db.execute(
                select(Lead.assigned_to, func.count(Lead.id))
                .where(
                    and_(
                        Lead.created_at >= since_date,
                        Lead.is_deleted == False,
                    )
                )
                .group_by(Lead.assigned_to)
            )
            lead_map = {uid: cnt for uid, cnt in lead_res.all()}

            users_rows = (
                await db.execute(
                    select(User).where(and_(*user_cond)).order_by(User.full_name.asc())
                )
            ).scalars().all()

            stats = []
            for u in users_rows:
                sc = scr_map.get(u.id, 0)
                cc = coun_map.get(u.id, 0)
                pc = pm_map.get(u.id, 0)
                lc = lead_map.get(u.id, 0)
                if not target_email and not target_name and (sc + cc + pc + lc) == 0:
                    continue
                role_val = str(u.role.value if hasattr(u.role, "value") else u.role)
                stats.append(
                    {
                        "user_id": u.id,
                        "name": u.full_name,
                        "email": u.email,
                        "role": role_val,
                        "emp_type": u.emp_type,
                        "screenings": sc,
                        "counselings": cc,
                        "placement_mappings": pc,
                        "leads_assigned": lc,
                    }
                )
            stats.sort(
                key=lambda x: x["screenings"] + x["counselings"] + x["placement_mappings"] + x["leads_assigned"],
                reverse=True,
            )

            scope_note = (
                "(all staff)"
                if privileged and not params.get("email") and not params.get("name")
                else f"for {target_email or target_name}"
            )
            msg = f"Retrieved performance stats {scope_note} over the last {days} days."
            perf_summary = ", ".join([f"{s['name']}({s['screenings']})" for s in stats])
            return ToolResult(
                success=True,
                message=msg,
                data={
                    "performance_stats": stats,
                    "REVEAL_DATA": f"STAFF_PERFORMANCE: {perf_summary}"
                }
            )

        except Exception as e:
            logger.exception("Error in get_user_performance tool")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Training Analytics ────────────────────────────────────────────────────────

class GetTrainingAnalyticsTool(BaseTool):
    """
    Retrieves global training statistics including batch counts and dropout rates.
    """
    definition = ToolDefinition(
        name="get_training_analytics",
        description="Get global training statistics: candidate statuses, batch allocations, and dropout rates.",
        category="training",
        is_read_only=True,
        parameters={}
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            # Status Counts
            query = select(
                TrainingCandidateAllocation.status,
                func.count(TrainingCandidateAllocation.id)
            ).group_by(TrainingCandidateAllocation.status)
            
            result = await db.execute(query)
            counts = {row[0]: row[1] for row in result.all()}
            
            total = sum(counts.values())
            dropout_count = counts.get("dropped_out", 0)
            in_training = counts.get("in_training", 0)
            completed = counts.get("completed", 0)

            msg = f"Training Status: {in_training} in training, {completed} completed, {dropout_count} dropouts."
            return ToolResult(
                success=True,
                message=msg,
                data={
                    "status_counts": counts,
                    "REVEAL_DATA": f"TRAINING_STATS: Total({total}), Active({in_training}), Completed({completed}), Dropouts({dropout_count})"
                }
            )

        except Exception as e:
            logger.exception("Error in get_training_analytics tool")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── DSR Operations ───────────────────────────────────────────────────────────

class GetDSROperationsTool(BaseTool):
    """
    Finds missing or pending DSR entries for the current day or a range.
    """
    definition = ToolDefinition(
        name="get_dsr_status",
        description="Check DSR submission status: find which users have not submitted their report for today.",
        category="training",
        is_read_only=True,
        parameters={
            "report_date": ToolParameterSchema(type="string", description="ISO date (YYYY-MM-DD), defaults to today")
        }
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        try:
            # ── RBAC ENFORCEMENT ──────────────────────────────────────────────
            # DSR compliance report is restricted to Admin, Manager, and Superuser.
            privileged = user.is_superuser or user.role in (UserRole.ADMIN, UserRole.MANAGER)
            if not privileged:
                return ToolResult(
                    success=False,
                    message="🔐 Access denied. DSR compliance reports are restricted to Admin and Manager roles.",
                    error="RBAC_DENIED"
                )
            # ─────────────────────────────────────────────────────────────────

            report_date_str = params.get("report_date")
            if report_date_str:
                report_date = date.fromisoformat(report_date_str)
            else:
                # Use IST today for business reporting
                now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
                report_date = now_ist.date()

            # Find users who DON'T have a submitted DSR for this date
            # 1. Subquery of users with DSRs
            subq = select(DSREntry.user_id).where(
                and_(DSREntry.report_date == report_date, DSREntry.status == DSRStatus.SUBMITTED)
            )
            
            # 2. Users NOT in that list (excluding superusers and inactive)
            query = select(User.full_name, User.email).where(
                and_(User.id.notin_(subq), User.is_active == True, User.is_superuser == False)
            )
            
            result = await db.execute(query)
            missing_users = [{"name": r.full_name, "email": r.email} for r in result.all()]

            msg = f"Found {len(missing_users)} users who have NOT submitted DSR for {report_date}."
            return ToolResult(
                success=True,
                message=msg,
                data={
                    "missing_users": missing_users,
                    "count": len(missing_users),
                    "REVEAL_DATA": f"PENDING_DSR_COUNT: {len(missing_users)} users missing for {report_date}"
                }
            )

        except Exception as e:
            logger.exception("Error in get_dsr_status tool")
            return ToolResult(success=False, message=str(e), error=str(e))


# ── Registration ─────────────────────────────────────────────────────────────

registry.register(GetUserPerformanceTool())
registry.register(GetTrainingAnalyticsTool())
registry.register(GetDSROperationsTool())
