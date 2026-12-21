from __future__ import annotations
"""MCP Resources for WinVinaya MIS (`mis://schema/glossary` and `mis://reports/monthly/{yyyy-mm}`)."""

import calendar
import json
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.mcp.tools.mis_tools import GetMISDashboardTool
from app.models.user import User

GLOSSARY_DATA: dict[str, Any] = {
    "organization": "WinVinaya Foundation",
    "system": "WinVinaya CRM & MIS",
    "candidate_funnel_stages": [
        "1. Registered (candidates table)",
        "2. Screened (candidate_screenings table: status e.g. Selected, Rejected, Pending)",
        "3. Counselled (candidate_counseling table: status pending | selected | rejected)",
        "4. Allocated to Training Batch (training_candidate_allocations: allocated | in_training | completed | dropped_out | placed)",
        "5. Mapped to Job Role (placement_mappings: mapped -> shortlisted -> interview_l1..l5 -> technical_round -> hr_round -> offer_made -> offer_accepted -> joined)",
    ],
    "placement_pipeline_stages": {
        "mapped": "Candidate mapped to a job role for consideration",
        "shortlisted": "Shortlisted for employer submission",
        "interview_l1": "Level 1 interview stage",
        "interview_l2": "Level 2 interview stage",
        "interview_l3": "Level 3 interview stage",
        "technical_round": "Technical assessment/interview round",
        "hr_round": "HR round",
        "offer_made": "Employer extended a formal job offer",
        "offer_accepted": "Candidate accepted the offer",
        "offer_rejected": "Candidate declined the offer",
        "joined": "Candidate has joined the company",
        "not_joined": "Candidate accepted offer but did not join",
        "rejected": "Rejected during screening or interview",
        "dropped": "Candidate withdrew from the process",
        "on_hold": "Pipeline on hold",
    },
    "user_roles": [
        "admin",
        "manager",
        "sourcing",
        "placement",
        "trainer",
        "counselor",
        "project_coordinator",
        "developer",
        "marketing",
    ],
    "auditable_modules": {
        "screening": "candidate_screenings.screened_by_id -> users.id",
        "unscreened_candidates": "candidate_assignments.user_id -> users.id (sourcing owner; NULL = no staff assigned)",
        "counseling": "candidate_counseling.counselor_id -> users.id (fallback: counselor_name)",
        "candidates": "candidate_assignments.user_id -> users.id (sourcing owner)",
        "documents": "candidate_documents.uploaded_by_id -> users.id",
        "training_batches": "training_batches.owner_id -> users.id",
        "training_allocations": "training_batches.owner_id -> users.id",
        "attendance": "training_batch_plans.trainer_user_id -> users.id (fallback: trainer / batch owner)",
        "training_assignments": "training_assignments.trainer_id -> users.id",
        "mock_interviews": "training_mock_interviews.interviewer_id -> users.id (fallback: interviewer_name)",
        "candidate_analysis": "training_candidate_analysis.analyst_name / batch owner",
        "job_roles": "job_roles.created_by_id -> users.id",
        "placement_mappings": "placement_mappings.mapped_by_id -> users.id",
        "placement_interviews": "placement_interviews.interviewer_id / scheduled_by_id -> users.id",
        "placement_offers": "placement_offers.offered_by_id -> users.id",
        "dsr_entries": "dsr_entries.user_id -> users.id",
        "dsr_activities": "dsr_activity_assignments / assigned_to / project.owner_id -> users.id",
        "crm_leads": "leads.assigned_to -> users.id",
        "crm_deals": "deals.assigned_to -> users.id",
        "crm_tasks": "crm_tasks.assigned_to -> users.id (also created_by)",
        "tickets": "tickets.user_id -> users.id",
    },
    "screening_statuses_and_reasons": {
        "statuses": ["Completed", "In Progress", "Rejected"],
        "reason_field": "others.reason (UI label: Reason / Classification)",
        "comments_field": "others.comments (UI label: Detailed Screening Comments)",
        "valid_reasons_by_status": {
            "Rejected": [
                "No Response",
                "Not Interested",
                "Domain Specific",
                "Studying",
                "Working",
            ],
            "In Progress": [
                "Follow-up Required",
                "Assessment Sent",
                "Assessment Completed",
            ],
        },
        "notes": "Consent Management is only applicable when screening status is 'Completed'. For 'Rejected' and 'In Progress', check `others.reason` and `others.comments` using `aggregate_module_field`.",
        "completed_expected_fields": [
            "screened_by_id",
            "status",
            "consent_status (accepted/agreed with consent_at timestamp)",
            "skills.technical_skills & skills.soft_skills",
            "previous_training (plus training_details if attended_any_training=true, winvinaya_year/winvinaya_batch if is_winvinaya_student=true)",
            "others.source_of_info",
            "others.family_annual_income",
            "others.ready_to_relocate_bangalore",
            "others.comments",
            "family_details (name, relation, 10-digit phone, occupation)",
            "documents: resume, degree_qualification, and disability_certificate (if candidate is disabled)",
            "dynamic_fields (entity_type='screening', is_required=true)",
        ],
    },
}


def list_mcp_resources() -> list[dict[str, Any]]:
    """Return static MCP resources."""
    today = date.today()
    ym = f"{today.year:04d}-{today.month:02d}"
    return [
        {
            "uri": "mis://schema/glossary",
            "name": "WinVinaya MIS Glossary & Funnel Definitions",
            "description": "Definitions of candidate funnel stages, placement pipeline stages, and statuses.",
            "mimeType": "application/json",
        },
        {
            "uri": f"mis://reports/monthly/{ym}",
            "name": f"Monthly MIS Report ({ym})",
            "description": f"Pre-computed WinVinaya MIS funnel metrics for {ym}.",
            "mimeType": "application/json",
        },
    ]


def list_mcp_resource_templates() -> list[dict[str, Any]]:
    """Return dynamic MCP resource templates."""
    return [
        {
            "uriTemplate": "mis://reports/monthly/{yyyy_mm}",
            "name": "Monthly MIS Report by Month (YYYY-MM)",
            "description": "WinVinaya MIS funnel KPIs for a specific month in YYYY-MM format.",
            "mimeType": "application/json",
        }
    ]


async def read_mcp_resource(uri: str, ro_db: AsyncSession, user: User) -> dict[str, Any]:
    """Read an MCP resource by URI."""
    if uri in ("mis://schema/glossary", "mis://glossary"):
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(GLOSSARY_DATA, indent=2),
                }
            ]
        }

    prefix = "mis://reports/monthly/"
    if uri.startswith(prefix):
        ym = uri[len(prefix):].strip()
        parts = ym.split("-")
        if len(parts) != 2:
            raise ValueError(f"Invalid month format '{ym}'. Expected YYYY-MM.")
        year, month = int(parts[0]), int(parts[1])
        _, last_day = calendar.monthrange(year, month)
        start_date = f"{year:04d}-{month:02d}-01"
        end_date = f"{year:04d}-{month:02d}-{last_day:02d}"

        tool = GetMISDashboardTool()
        res = await tool.execute({"start_date": start_date, "end_date": end_date}, ro_db, user)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(
                        {"month": ym, "summary": res.message, "metrics": res.data},
                        default=str,
                        indent=2,
                    ),
                }
            ]
        }

    raise ValueError(f"Resource not found: {uri}")

