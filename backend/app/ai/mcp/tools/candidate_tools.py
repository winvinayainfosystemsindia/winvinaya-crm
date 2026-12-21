"""
AI Engine — Candidate Tools
==========================

Tools for searching, counting, and analyzing candidate registrations.
"""

from __future__ import annotations

import logging
from typing import Any, TYPE_CHECKING

from app.ai.brain.schemas import ToolDefinition, ToolParameterSchema, ToolResult
from app.ai.mcp.base_tool import BaseTool
from app.ai.mcp.registry import registry
from app.repositories.candidate_repository import CandidateRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models.user import User

logger = logging.getLogger(__name__)


# ── Search/Count Candidates ──────────────────────────────────────────────────

class SearchCandidatesTool(BaseTool):
    """
    Search for registered candidates or get registration statistics (counts).
    Supports filtering by screening status (e.g. 'not_screened'), assignment status
    ('assigned' / 'unassigned'), and assigned staff name/email.
    """
    definition = ToolDefinition(
        name="search_candidates",
        description=(
            "Search and list registered candidates by name/email/phone/city, with optional filters for "
            "`screening_status` ('not_screened', 'screened', 'Completed', 'Rejected', 'In Progress'), "
            "`assignment_status` ('assigned' or 'unassigned'), `assigned_to` (staff name/email), and pagination "
            "(`offset`, `limit` up to 50). Returns registration date, screening status, and assigned staff per candidate."
        ),
        category="placement",
        is_read_only=True,
        parameters={
            "query": ToolParameterSchema(
                type="string",
                description="Search term (name, email, phone, or city)"
            ),
            "screening_status": ToolParameterSchema(
                type="string",
                description="Optional filter: 'not_screened' / 'unscreened', 'screened', or a specific screening status ('Completed', 'Rejected', 'In Progress')"
            ),
            "assignment_status": ToolParameterSchema(
                type="string",
                description="Optional filter: 'assigned' (has sourcing staff) or 'unassigned' (no staff assigned)"
            ),
            "assigned_to": ToolParameterSchema(
                type="string",
                description="Optional staff name/username/email filter (supports comma-separated names)"
            ),
            "include_stats": ToolParameterSchema(
                type="boolean",
                description="If true, returns overall statistics like total count, gender breakdown, etc.",
                default=False
            ),
            "limit": ToolParameterSchema(
                type="integer",
                description="Number of records to return (default 10, max 50)",
                default=10
            ),
            "offset": ToolParameterSchema(
                type="integer",
                description="Pagination offset (default 0)",
                default=0
            ),
        },
        required_parameters=[]
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        from sqlalchemy import and_, func, or_, select
        from sqlalchemy.orm import aliased
        from app.models.candidate import Candidate
        from app.models.candidate_assignment import CandidateAssignment
        from app.models.candidate_screening import CandidateScreening
        from app.models.user import User as UserModel

        try:
            repo = CandidateRepository(db)
            include_stats = bool(params.get("include_stats", False))
            query = params.get("query")
            scr_filter = (params.get("screening_status") or "").strip()
            asg_filter = (params.get("assignment_status") or "").strip().lower()
            assigned_to = (params.get("assigned_to") or "").strip()
            try:
                limit = max(1, min(int(params.get("limit") or 10), 50))
            except (TypeError, ValueError):
                limit = 10
            try:
                offset = max(0, int(params.get("offset") or 0))
            except (TypeError, ValueError):
                offset = 0

            has_filters = bool(query or scr_filter or asg_filter or assigned_to)
            result_data: dict[str, Any] = {}
            message_parts: list[str] = []

            # 1. Fetch Stats if requested or unfiltered
            if include_stats or not has_filters:
                stats = await repo.get_stats()
                result_data["stats"] = stats
                message_parts.append(f"Total: {stats.get('total', 0)}")
                message_parts.append(f"Today: {stats.get('today_count', 0)}")

            # 2. Filtered query with screening & sourcing assignment attribution
            asg_user = aliased(UserModel)
            conds = [Candidate.is_deleted == False]

            if query:
                pat = f"%{query.strip()}%"
                conds.append(
                    or_(
                        Candidate.name.ilike(pat),
                        Candidate.email.ilike(pat),
                        Candidate.phone.ilike(pat),
                        Candidate.city.ilike(pat),
                    )
                )

            scr_low = scr_filter.lower()
            if scr_low in ("not_screened", "not screened", "unscreened"):
                conds.append(CandidateScreening.id.is_(None))
            elif scr_low == "screened":
                conds.append(CandidateScreening.id.is_not(None))
            elif scr_low:
                conds.append(func.lower(func.coalesce(CandidateScreening.status, "")) == scr_low)

            if asg_filter == "assigned":
                conds.append(CandidateAssignment.user_id.is_not(None))
            elif asg_filter == "unassigned":
                conds.append(CandidateAssignment.user_id.is_(None))

            if assigned_to:
                terms = [t.strip() for t in assigned_to.split(",") if t.strip()]
                if terms:
                    per_term = []
                    for term in terms:
                        tp = f"%{term}%"
                        per_term.append(
                            or_(
                                asg_user.full_name.ilike(tp),
                                asg_user.username.ilike(tp),
                                asg_user.email.ilike(tp),
                            )
                        )
                    conds.append(or_(*per_term))

            base_joins = (
                select(
                    Candidate,
                    CandidateScreening.id,
                    CandidateScreening.status,
                    CandidateAssignment.user_id,
                    CandidateAssignment.assigned_at,
                    asg_user.full_name,
                    asg_user.email,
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
                .outerjoin(asg_user, asg_user.id == CandidateAssignment.user_id)
                .where(and_(*conds))
            )

            count_stmt = (
                select(func.count(Candidate.id))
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
                .outerjoin(asg_user, asg_user.id == CandidateAssignment.user_id)
                .where(and_(*conds))
            )

            total_matching = (await db.execute(count_stmt)).scalar() or 0
            rows = (
                await db.execute(
                    base_joins.order_by(Candidate.created_at.desc(), Candidate.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            ).all()

            candidates_out = []
            for c, scr_id, scr_status, asg_uid, asg_at, asg_name, asg_email in rows:
                reg_date = c.created_at.strftime("%Y-%m-%d") if c.created_at else None
                candidates_out.append(
                    {
                        "id": c.id,
                        "name": c.name,
                        "city": c.city,
                        "gender": c.gender,
                        "email": c.email,
                        "phone": c.phone,
                        "created_at": str(c.created_at),
                        "registered_date": reg_date,
                        "screening_status": (scr_status or "In Progress") if scr_id is not None else "Not Screened",
                        "assignment_status": "Assigned" if asg_uid is not None else "Unassigned",
                        "assigned_to_id": asg_uid,
                        "assigned_to_name": asg_name,
                        "assigned_to_email": asg_email,
                        "assigned_at": str(asg_at) if asg_at else None,
                    }
                )

            result_data["candidates"] = candidates_out
            result_data["total_matching"] = total_matching
            result_data["offset"] = offset
            result_data["limit"] = limit
            result_data["has_more"] = (offset + len(candidates_out)) < total_matching

            if query:
                message_parts.append(f"Found {total_matching} candidates matching '{query}'.")
            elif has_filters:
                message_parts.append(f"Found {total_matching} matching candidate(s) (offset={offset}).")

            # If we fetched stats, build a very explicit message
            if "stats" in result_data:
                s = result_data["stats"]
                message_parts.append(f"TOTAL_REGISTERED_CANDIDATES: {s.get('total', 0)}")
                message_parts.append(f"NEW_TODAY: {s.get('today_count', 0)}")
                message_parts.append(f"GENDER: Male({s.get('male', 0)}), Female({s.get('female', 0)}), Others({s.get('others', 0)})")

                # Add a high-priority summary for the LLM synthesis logic
                result_data["REVEAL_DATA"] = f"ACTUAL_CANDIDATE_COUNT: {s.get('total', 0)}"

            return ToolResult(
                success=True,
                message=" | ".join(message_parts) if message_parts else "Successfully retrieved candidate data.",
                data=result_data
            )

        except Exception as e:
            logger.exception("Error in search_candidates tool")
            return ToolResult(success=False, message=f"Failed to retrieve candidates: {str(e)}", error=str(e))


# ── Candidate Demographics & Analytics ──────────────────────────────────────

class GetCandidateAnalyticsTool(BaseTool):
    """
    Full demographic breakdown analytics for candidates.
    Handles education qualification, city, disability, experience, and screening distributions.
    Routes all 'how many X', 'breakdown', 'distribution' questions about candidates.
    """
    definition = ToolDefinition(
        name="get_candidate_analytics",
        description=(
            "Get detailed demographic breakdowns and analytics for registered candidates. "
            "Use this for: education/qualification breakdown, city/district/state distribution, "
            "disability type stats, work experience distribution, screening status distribution, "
            "gender breakdown, or any 'how many candidates are X' question."
        ),
        category="placement",
        is_read_only=True,
        parameters={
            "breakdown_type": ToolParameterSchema(
                type="string",
                description=(
                    "Type of breakdown to compute. One of: "
                    "'education' (qualification/degree levels), "
                    "'city' (top cities), "
                    "'state' (state distribution), "
                    "'disability' (disability type counts), "
                    "'experience' (experienced vs freshers), "
                    "'screening' (screening status distribution), "
                    "'gender' (male/female/others count), "
                    "'all' (all breakdowns at once)."
                ),
                default="all"
            ),
            "top_n": ToolParameterSchema(
                type="integer",
                description="Return top N items for city/state/education breakdowns (default 10).",
                default=10
            )
        },
        required_parameters=[]
    )

    async def execute(self, params: dict[str, Any], db: "AsyncSession", user: "User") -> ToolResult:
        from sqlalchemy import select, func, text
        from app.models.candidate import Candidate
        from app.models.candidate_screening import CandidateScreening
        from collections import Counter

        try:
            breakdown_type = (params.get("breakdown_type") or "all").lower()
            top_n = params.get("top_n", 10)
            result_data: dict[str, Any] = {}
            summary_parts: list[str] = []

            # ── Fetch all active candidates (lightweight columns only) ──────
            stmt = select(
                Candidate.gender,
                Candidate.city,
                Candidate.district,
                Candidate.state,
                Candidate.education_details,
                Candidate.work_experience,
                Candidate.disability_details,
            ).where(Candidate.is_deleted == False)
            rows = (await db.execute(stmt)).all()

            do_all = breakdown_type == "all"

            # ── Gender ───────────────────────────────────────────────────────
            if do_all or breakdown_type == "gender":
                gender_counter: Counter = Counter()
                for r in rows:
                    g = (r.gender or "Unknown").strip().title()
                    gender_counter[g] += 1
                result_data["gender"] = dict(gender_counter.most_common())
                summary_parts.append(
                    "Gender: " + ", ".join(f"{k}({v})" for k, v in gender_counter.most_common())
                )

            # ── Education / Qualification ─────────────────────────────────
            if do_all or breakdown_type == "education":
                edu_counter: Counter = Counter()
                for r in rows:
                    ed = r.education_details or {}
                    degrees = ed.get("degrees") or []
                    if not isinstance(degrees, list):
                        degrees = [degrees]
                    if degrees:
                        for deg in degrees:
                            level = None
                            if isinstance(deg, dict):
                                # Try common keys: degree_name, degree, level, qualification
                                level = (
                                    deg.get("degree_name")
                                    or deg.get("degree")
                                    or deg.get("level")
                                    or deg.get("qualification")
                                    or deg.get("course")
                                )
                            elif isinstance(deg, str):
                                level = deg
                            if level:
                                edu_counter[str(level).strip()] += 1
                    else:
                        edu_counter["Not Provided"] += 1

                top_edu = edu_counter.most_common(top_n)
                result_data["education_breakdown"] = dict(top_edu)
                summary_parts.append(
                    "Education: " + ", ".join(f"{k}({v})" for k, v in top_edu)
                )

            # ── City Distribution ─────────────────────────────────────────
            if do_all or breakdown_type == "city":
                city_counter: Counter = Counter(
                    (r.city or "Unknown").strip().title() for r in rows
                )
                top_cities = city_counter.most_common(top_n)
                result_data["city_breakdown"] = dict(top_cities)
                summary_parts.append(
                    "Top Cities: " + ", ".join(f"{k}({v})" for k, v in top_cities)
                )

            # ── State Distribution ────────────────────────────────────────
            if do_all or breakdown_type == "state":
                state_counter: Counter = Counter(
                    (r.state or "Unknown").strip().title() for r in rows
                )
                top_states = state_counter.most_common(top_n)
                result_data["state_breakdown"] = dict(top_states)
                summary_parts.append(
                    "Top States: " + ", ".join(f"{k}({v})" for k, v in top_states)
                )

            # ── Disability ────────────────────────────────────────────────
            if do_all or breakdown_type == "disability":
                dis_counter: Counter = Counter()
                for r in rows:
                    dd = r.disability_details or {}
                    is_disabled = str(dd.get("is_disabled", "false")).lower() == "true"
                    if is_disabled:
                        dtype = dd.get("disability_type") or "Unspecified"
                        dis_counter[str(dtype).strip()] += 1
                    else:
                        dis_counter["No Disability"] += 1
                result_data["disability_breakdown"] = dict(dis_counter.most_common())
                summary_parts.append(
                    "Disability: " + ", ".join(f"{k}({v})" for k, v in dis_counter.most_common())
                )

            # ── Work Experience ───────────────────────────────────────────
            if do_all or breakdown_type == "experience":
                exp_counter: Counter = Counter()
                for r in rows:
                    we = r.work_experience or {}
                    is_exp = str(we.get("is_experienced", "false")).lower() == "true"
                    exp_counter["Experienced" if is_exp else "Fresher"] += 1
                result_data["experience_breakdown"] = dict(exp_counter)
                summary_parts.append(
                    "Experience: " + ", ".join(f"{k}({v})" for k, v in exp_counter.items())
                )

            # ── Screening Status ──────────────────────────────────────────
            if do_all or breakdown_type == "screening":
                sc_stmt = select(
                    CandidateScreening.status,
                    func.count(CandidateScreening.id)
                ).group_by(CandidateScreening.status)
                sc_rows = (await db.execute(sc_stmt)).all()
                sc_counter: dict = {}
                for status, cnt in sc_rows:
                    key = status if status else "Pending/In Progress"
                    sc_counter[key] = sc_counter.get(key, 0) + cnt
                not_screened = len(rows) - sum(sc_counter.values())
                if not_screened > 0:
                    sc_counter["Not Screened"] = not_screened
                result_data["screening_breakdown"] = sc_counter
                summary_parts.append(
                    "Screening: " + ", ".join(f"{k}({v})" for k, v in sc_counter.items())
                )

            total = len(rows)
            result_data["total_candidates"] = total
            reveal = f"CANDIDATE_ANALYTICS ({total} total): " + " | ".join(summary_parts)

            return ToolResult(
                success=True,
                message=f"Analytics for {total} candidates — " + "; ".join(summary_parts),
                data={**result_data, "REVEAL_DATA": reveal}
            )

        except Exception as e:
            logger.exception("Error in get_candidate_analytics tool")
            return ToolResult(success=False, message=f"Analytics failed: {str(e)}", error=str(e))


# ── Registration ─────────────────────────────────────────────────────────────

registry.register(SearchCandidatesTool())
registry.register(GetCandidateAnalyticsTool())
