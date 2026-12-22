"""Tests for read-only MCP cross-module audit & staff attribution tools."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone

os.environ.setdefault("POSTGRES_SERVER", "localhost")
os.environ.setdefault("POSTGRES_USER", "postgres")
os.environ.setdefault("POSTGRES_PASSWORD", "password")
os.environ.setdefault("POSTGRES_DB", "testdb")
os.environ.setdefault("SECRET_KEY", "test-secret-key")

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.mcp.tools.audit_tools import (
    AggregateModuleFieldTool,
    AuditModuleDataTool,
    GetActivityAuditLogsTool,
    ListModuleRecordsTool,
    ListStaffUsersTool,
)
from app.mcp_server.guard import cap_rows_and_count
from app.ai.mcp.tools.candidate_tools import SearchCandidatesTool
from app.ai.mcp.tools.mis_tools import (
    GetCandidateProfileTool,
    GetScreeningFunnelTool,
)
from app.ai.mcp.tools.operational_tools import GetUserPerformanceTool
from app.mcp_server.adapter import list_mcp_tools
from app.mcp_server.config import mcp_settings
from app.mcp_server.main import mcp_health
from app.mcp_server.prompts import get_mcp_prompt, list_mcp_prompts
from app.mcp_server.resources import GLOSSARY_DATA
from app.models.activity_log import ActionType, ActivityLog
from app.models.candidate import Candidate
from app.models.candidate_assignment import CandidateAssignment
from app.models.candidate_counseling import CandidateCounseling
from app.models.candidate_document import CandidateDocument
from app.models.candidate_screening import CandidateScreening
from app.models.company import Company, CompanyStatus
from app.models.contact import Contact
from app.models.crm_activity_log import CRMActivityLog, CRMActivityType, CRMEntityType
from app.models.crm_task import CRMTask
from app.models.deal import Deal
from app.models.dsr_activity import DSRActivity, activity_assignments
from app.models.dsr_entry import DSREntry, DSRStatus
from app.models.dsr_project import DSRProject
from app.models.dynamic_field import DynamicField
from app.models.job_role import JobRole, JobRoleStatus
from app.models.lead import Lead, LeadSource, LeadStatus
from app.models.placement_interview import PlacementInterview
from app.models.placement_mapping import PlacementMapping, PlacementStatus
from app.models.placement_offer import OfferResponse, PlacementOffer
from app.models.ticket import Ticket, TicketCategory, TicketPriority, TicketStatus
from app.models.training_assignment import TrainingAssignment
from app.models.training_attendance import TrainingAttendance
from app.models.training_batch import TrainingBatch
from app.models.training_batch_plan import TrainingBatchPlan
from app.models.training_candidate_allocation import TrainingCandidateAllocation
from app.models.training_candidate_analysis import TrainingCandidateAnalysis
from app.models.training_mock_interview import TrainingMockInterview
from app.models.user import User, UserRole

# Explicit table list avoids PostgreSQL-only UUID column in Notification.__table__
TEST_TABLES = [
    User.__table__,
    Candidate.__table__,
    CandidateAssignment.__table__,
    CandidateScreening.__table__,
    CandidateCounseling.__table__,
    CandidateDocument.__table__,
    DynamicField.__table__,
    TrainingBatch.__table__,
    TrainingBatchPlan.__table__,
    TrainingCandidateAllocation.__table__,
    TrainingAttendance.__table__,
    TrainingAssignment.__table__,
    TrainingMockInterview.__table__,
    TrainingCandidateAnalysis.__table__,
    Company.__table__,
    Contact.__table__,
    JobRole.__table__,
    PlacementMapping.__table__,
    PlacementInterview.__table__,
    PlacementOffer.__table__,
    DSRProject.__table__,
    DSRActivity.__table__,
    activity_assignments,
    DSREntry.__table__,
    Lead.__table__,
    Deal.__table__,
    CRMTask.__table__,
    CRMActivityLog.__table__,
    Ticket.__table__,
    ActivityLog.__table__,
]


@pytest.fixture
async def seeded_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        for table in TEST_TABLES:
            await conn.run_sync(table.create)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        today = now.date()

        admin = User(
            email="admin@winvinaya.com",
            username="admin_user",
            hashed_password="x",
            full_name="Admin User",
            role=UserRole.ADMIN,
            is_active=True,
            is_superuser=True,
            emp_type="FTE",
        )
        rathna = User(
            email="rathna@winvinaya.com",
            username="rathna",
            hashed_password="x",
            full_name="Rathna Devi",
            role=UserRole.SOURCING,
            is_active=True,
            emp_type="FTE",
        )
        mari = User(
            email="mari@winvinaya.com",
            username="mari",
            hashed_password="x",
            full_name="Mari Muthu",
            role=UserRole.SOURCING,
            is_active=True,
            emp_type="FTE",
        )
        gayathri = User(
            email="gayathri@winvinaya.com",
            username="gayathri",
            hashed_password="x",
            full_name="Gayathri S",
            role=UserRole.COUNSELOR,
            is_active=True,
            emp_type="Contract",
        )
        yogasri = User(
            email="yogasri@winvinaya.com",
            username="yogasri",
            hashed_password="x",
            full_name="Yogasri K",
            role=UserRole.TRAINER,
            is_active=True,
            emp_type="FTE",
        )
        db.add_all([admin, rathna, mari, gayathri, yogasri])
        await db.flush()

        # Dynamic required field for screening
        db.add(
            DynamicField(
                entity_type="screening",
                name="willing_for_training",
                label="Willing for Training",
                field_type="single_choice",
                is_required=True,
                order=1,
            )
        )

        # Candidates
        c1 = Candidate(
            name="Aarav Kumar",
            gender="Male",
            email="aarav@example.com",
            phone="9000000001",
            pincode="560001",
            city="Bengaluru",
            district="Bengaluru Urban",
            state="Karnataka",
            dob=date(1999, 1, 10),
            disability_details={"type": "Locomotor"},
            education_details={"degree": "BSc"},
            guardian_details={"name": "Parent 1"},
        )
        c2 = Candidate(
            name="Bhavna Rao",
            gender="Female",
            email="bhavna@example.com",
            phone="9000000002",
            pincode="600001",
            city="Chennai",
            district="Chennai",
            state="Tamil Nadu",
        )
        c3 = Candidate(
            name="Charan M",
            gender="Male",
            email="charan@example.com",
            phone="9000000003",
            pincode="500001",
            city="Hyderabad",
            district="Hyderabad",
            state="Telangana",
        )
        c4 = Candidate(
            name="Divya P",
            gender="Female",
            email="divya@example.com",
            phone="9000000004",
            pincode="560002",
            city="Bengaluru",
            district="Bengaluru Urban",
            state="Karnataka",
        )
        db.add_all([c1, c2, c3, c4])
        await db.flush()

        # Candidate assignment + document
        db.add(
            CandidateAssignment(
                candidate_id=c1.id,
                user_id=rathna.id,
                assigned_by_id=admin.id,
                assigned_at=now,
            )
        )
        db.add(
            CandidateDocument(
                candidate_id=c1.id,
                document_type="resume",
                document_name="aarav_resume.pdf",
                file_path="/uploads/aarav_resume.pdf",
                file_size=12345,
                mime_type="application/pdf",
                document_source="trainer",
                uploaded_by_id=rathna.id,
            )
        )

        # Screening records: Rathna clean, Mari missing/placeholder, Gayathri missing dynamic field, 1 unattributed
        db.add(
            CandidateScreening(
                candidate_id=c1.id,
                screened_by_id=rathna.id,
                status="Selected",
                consent_status="agreed",
                consent_at=now,
                skills={"technical_skills": ["Excel"], "soft_skills": ["Communication"]},
                previous_training={"attended_any_training": False, "is_winvinaya_student": False},
                documents_upload={
                    "resume": True,
                    "disability_certificate": True,
                    "degree_qualification": True,
                },
                family_details=[
                    {"name": "Father", "relation": "father", "phone": "9876543210", "occupation": "Salaried"}
                ],
                others={
                    "willing_for_training": "Yes",
                    "ready_to_relocate_bangalore": True,
                    "source_of_info": "LinkedIn",
                    "family_annual_income": "250000",
                    "comments": "All verified",
                },
            )
        )
        db.add(
            CandidateScreening(
                candidate_id=c2.id,
                screened_by_id=mari.id,
                status="Selected",
                consent_status="agreed",
                consent_at=None,  # issue: consent_missing_timestamp
                skills=None,  # issue: missing_skills
                previous_training=None,  # issue: missing_previous_training
                documents_upload={},  # issue: missing_documents_upload
                family_details=[],  # issue: missing_family_details
                others={"willing_for_training": "NA", "comments": "n/a"},  # placeholder values
            )
        )
        db.add(
            CandidateScreening(
                candidate_id=c3.id,
                screened_by_id=gayathri.id,
                status="Pending",
                consent_status="pending",
                skills={"excel": "basic"},
                previous_training={"attended": "no"},
                documents_upload={"id_proof": "yes"},
                family_details=[{"name": "Mother"}],
                others={"comments": "Good candidate"},  # missing required dynamic field willing_for_training
            )
        )
        db.add(
            CandidateScreening(
                candidate_id=c4.id,
                screened_by_id=None,  # issue: missing_screened_by
                status=None,  # issue: missing_status
                consent_status=None,  # issue: missing_consent_status
            )
        )

        # Counseling
        db.add(
            CandidateCounseling(
                candidate_id=c1.id,
                counselor_id=gayathri.id,
                counselor_name="Gayathri S",
                status="selected",
                counseling_date=now,
                feedback="Strong candidate",
                skills={"soft": "good"},
                others={"suitable_job_roles": ["Data Analyst"]},
            )
        )
        db.add(
            CandidateCounseling(
                candidate_id=c2.id,
                counselor_id=None,
                counselor_name="Gayathri S",
                status="pending",
                feedback=None,  # issue: missing_feedback
            )
        )

        # Training batch, allocation, mock interview
        batch = TrainingBatch(
            batch_name="BATCH-DA-01",
            status="running",
            owner_id=yogasri.id,
            start_date=today - timedelta(days=10),
            approx_close_date=today + timedelta(days=20),
            courses=["Excel", "SQL"],
            disability_types=["Locomotor"],
        )
        db.add(batch)
        await db.flush()

        db.add(
            TrainingCandidateAllocation(
                batch_id=batch.id,
                candidate_id=c1.id,
                status="in_training",
                is_dropout=False,
            )
        )
        db.add(
            TrainingMockInterview(
                batch_id=batch.id,
                candidate_id=c1.id,
                interviewer_id=yogasri.id,
                interviewer_name="Yogasri K",
                status="cleared",
                overall_rating=None,  # issue: completed_missing_rating
                feedback="NA",  # issue: completed_missing_feedback
                skills=None,  # issue: completed_missing_skills
            )
        )

        # CRM & Placement
        comp = Company(name="Acme Corp", status=CompanyStatus.ACTIVE)
        db.add(comp)
        await db.flush()

        contact = Contact(company_id=comp.id, first_name="Jane", last_name="Doe", email="jane@acme.com")
        db.add(contact)
        await db.flush()

        jr = JobRole(
            title="Data Analyst",
            status=JobRoleStatus.ACTIVE,
            company_id=comp.id,
            contact_id=contact.id,
            created_by_id=admin.id,
            no_of_vacancies=2,
            description="Analyze data",
            location={"cities": ["Bengaluru"]},
            salary_range={"min": 300000, "max": 500000},
            requirements={"skills": ["Excel"]},
            close_date=today + timedelta(days=30),
        )
        db.add(jr)
        await db.flush()

        pm = PlacementMapping(
            candidate_id=c1.id,
            job_role_id=jr.id,
            mapped_by_id=rathna.id,
            status=PlacementStatus.MAPPED,
            match_score=85.0,
            notes=None,  # issue: missing_or_placeholder_notes
            is_active=True,
        )
        db.add(pm)
        await db.flush()

        db.add(
            PlacementOffer(
                mapping_id=pm.id,
                candidate_id=c1.id,
                job_role_id=jr.id,
                offered_by_id=admin.id,
                offered_ctc=400000.0,
                offered_designation="Jr Analyst",
                offer_date=today,
                candidate_response=OfferResponse.ACCEPTED,
                joining_date=None,  # issue: accepted_missing_joining_date
            )
        )

        # DSR
        db.add(
            DSREntry(
                user_id=mari.id,
                report_date=today,
                status=DSRStatus.DRAFT,
                is_leave=False,
                items=[],  # issue: unsubmitted_draft, empty_work_items
            )
        )

        # Lead & Ticket
        db.add(
            Lead(
                assigned_to=rathna.id,
                title="CSR Lead",
                lead_source=LeadSource.WEBSITE,
                lead_status=LeadStatus.QUALIFIED,
                company_id=None,  # issue: missing_company
                contact_id=None,  # issue: missing_contact
            )
        )
        db.add(
            Ticket(
                ticket_number="TKT-001",
                title="Need help",
                description="Details here",
                status=TicketStatus.OPEN,
                priority=TicketPriority.MEDIUM,
                category=TicketCategory.TECHNICAL,
                user_id=yogasri.id,
            )
        )

        # Activity logs (system + CRM)
        db.add(
            ActivityLog(
                user_id=mari.id,
                action_type=ActionType.UPDATE,
                endpoint="/api/v1/candidates/2/screening",
                method="PUT",
                resource_type="screening",
                resource_id=2,
                status_code=200,
                changes={"before": {"skills": {"excel": "good"}}, "after": {"skills": None}},
            )
        )
        db.add(
            CRMActivityLog(
                entity_type=CRMEntityType.LEAD,
                entity_id=1,
                activity_type=CRMActivityType.STATUS_CHANGED,
                performed_by=rathna.id,
                summary="Moved lead to qualified",
                details={"old_value": "new", "new_value": "qualified"},
            )
        )
        await db.commit()

        yield {
            "db": db,
            "admin": admin,
            "rathna": rathna,
            "mari": mari,
            "gayathri": gayathri,
            "yogasri": yogasri,
            "c1": c1,
            "c2": c2,
            "c3": c3,
            "c4": c4,
        }

    await engine.dispose()


def test_mcp_catalog_prompts_and_glossary(monkeypatch):
    # Ensure tools are imported & registered
    import app.ai.mcp.tools  # noqa: F401

    admin = User(
        email="a@w.com", username="a", hashed_password="x", full_name="A",
        role=UserRole.ADMIN, is_active=True, is_superuser=True,
    )
    trainer = User(
        email="t@w.com", username="t", hashed_password="x", full_name="T",
        role=UserRole.TRAINER, is_active=True, is_superuser=False,
    )

    tools = list_mcp_tools(admin)
    names = {t["name"] for t in tools}
    for expected in (
        "list_staff_users",
        "audit_module_data",
        "list_module_records",
        "get_activity_audit_logs",
        "aggregate_module_field",
    ):
        assert expected in names
        tdef = next(t for t in tools if t["name"] == expected)
        assert tdef["annotations"]["readOnlyHint"] is True
        assert tdef["inputSchema"]["type"] == "object"

    # Trainer is not allowed on MCP
    assert list_mcp_tools(trainer) == []

    # Prompt & glossary
    prompt_names = {p["name"] for p in list_mcp_prompts()}
    assert "module_data_audit" in prompt_names
    prompt = get_mcp_prompt("module_data_audit", {"module": "screening", "staff_names": "Rathna, Mari"})
    assert "audit_module_data" in prompt["messages"][0]["content"]["text"]
    assert "aggregate_module_field" in prompt["messages"][0]["content"]["text"]
    assert "screening" in GLOSSARY_DATA["auditable_modules"]
    assert "Rejected" in GLOSSARY_DATA["screening_statuses_and_reasons"]["valid_reasons_by_status"]


@pytest.mark.asyncio
async def test_get_candidate_profile_exposes_screened_by_and_full_attribution(seeded_env):
    db = seeded_env["db"]
    admin = seeded_env["admin"]
    c1 = seeded_env["c1"]
    rathna = seeded_env["rathna"]
    yogasri = seeded_env["yogasri"]

    res = await GetCandidateProfileTool().execute({"candidate_id": c1.id}, db, admin)
    assert res.success is True
    profile = res.data["profile"]

    scr = profile["screening"]
    assert scr["screened_by_id"] == rathna.id
    assert scr["screened_by_name"] == "Rathna Devi"
    assert scr["screened_by_email"] == "rathna@winvinaya.com"
    assert scr["family_details"] == [
        {"name": "Father", "relation": "father", "phone": "9876543210", "occupation": "Salaried"}
    ]
    assert scr["documents_upload"]["resume"] is True
    assert scr["previous_training"]["attended_any_training"] is False
    assert scr["consent_at"] is not None

    assert profile["sourcing_assignment"]["assigned_to_name"] == "Rathna Devi"
    assert len(profile["documents"]) == 1
    assert profile["documents"][0]["uploaded_by_name"] == "Rathna Devi"
    assert profile["counseling"]["counselor_name"] == "Gayathri S"
    assert profile["training_batches"][0]["owner_name"] == "Yogasri K"
    assert profile["mock_interviews"][0]["interviewer_id"] == yogasri.id
    assert profile["placement_mappings"][0]["mapped_by_name"] == "Rathna Devi"


@pytest.mark.asyncio
async def test_list_staff_users_resolves_partial_names_and_rbac(seeded_env):
    db = seeded_env["db"]
    admin = seeded_env["admin"]
    mari = seeded_env["mari"]

    res = await ListStaffUsersTool().execute({"search": "Rathna, Mari"}, db, admin)
    assert res.success is True
    names = {u["full_name"] for u in res.data["users"]}
    assert names == {"Rathna Devi", "Mari Muthu"}

    res_emp = await ListStaffUsersTool().execute({"emp_type": "Contract"}, db, admin)
    assert [u["full_name"] for u in res_emp.data["users"]] == ["Gayathri S"]

    denied = await ListStaffUsersTool().execute({}, db, mari)
    assert denied.success is False
    assert denied.error == "RBAC_DENIED"


@pytest.mark.asyncio
async def test_audit_module_data_screening_attributes_errors_accurately(seeded_env):
    db = seeded_env["db"]
    admin = seeded_env["admin"]

    res = await AuditModuleDataTool().execute({"module": "screening"}, db, admin)
    assert res.success is True
    summary = res.data["overall_summary"]
    assert summary["total_records"] == 4
    assert summary["clean_records"] == 1
    assert summary["records_with_issues"] == 3
    assert summary["unattributed_records"] == 1
    assert "willing_for_training" in res.data["dynamic_fields_checked"]

    by_staff = {row["staff_name"]: row for row in res.data["by_staff"]}
    assert by_staff["Rathna Devi"]["clean_records"] == 1
    assert by_staff["Rathna Devi"]["records_with_issues"] == 0

    mari_issues = by_staff["Mari Muthu"]["issue_breakdown"]
    assert "missing_skills" in mari_issues
    assert "missing_family_details" in mari_issues
    assert "consent_missing_timestamp" in mari_issues
    assert "placeholder_value:willing_for_training" in mari_issues
    assert "placeholder_value:comments" in mari_issues

    gayathri_issues = by_staff["Gayathri S"]["issue_breakdown"]
    assert "missing_required_field:willing_for_training" in gayathri_issues

    unattr_issues = by_staff["Unattributed (NULL)"]["issue_breakdown"]
    assert "missing_screened_by" in unattr_issues

    # Comma-separated staff_name filter + pagination
    filtered = await AuditModuleDataTool().execute(
        {"module": "screening", "staff_name": "Rathna,Mari", "only_issues": True, "limit": 1, "offset": 0},
        db,
        admin,
    )
    assert filtered.success is True
    assert filtered.data["overall_summary"]["total_records"] == 2
    assert len(filtered.data["flagged_records"]) == 1
    assert filtered.data["flagged_records"][0]["staff_name"] == "Mari Muthu"


@pytest.mark.asyncio
async def test_audit_module_data_across_multiple_modules(seeded_env):
    db = seeded_env["db"]
    admin = seeded_env["admin"]

    checks = {
        "counseling": "missing_feedback",
        "mock_interviews": "completed_missing_rating",
        "placement_mappings": "missing_or_placeholder_notes",
        "placement_offers": "accepted_missing_joining_date",
        "dsr_entries": "empty_work_items",
        "crm_leads": "missing_company",
        "tickets": None,
    }
    for mod, expected_issue in checks.items():
        res = await AuditModuleDataTool().execute({"module": mod}, db, admin)
        assert res.success is True, f"Failed for module {mod}: {res.error}"
        if expected_issue:
            assert expected_issue in res.data["overall_summary"]["issue_counts"], (
                f"Expected '{expected_issue}' in {mod}: {res.data['overall_summary']['issue_counts']}"
            )


@pytest.mark.asyncio
async def test_list_module_records_and_activity_audit_logs(seeded_env):
    db = seeded_env["db"]
    admin = seeded_env["admin"]

    recs = await ListModuleRecordsTool().execute(
        {"module": "screening", "staff_name": "Mari"}, db, admin
    )
    assert recs.success is True
    assert recs.data["total_count"] == 1
    r0 = recs.data["records"][0]
    assert r0["screened_by_name"] == "Mari Muthu"
    assert r0["others"]["comments"] == "n/a"
    assert "missing_skills" in r0["audit_issues"]

    sys_logs = await GetActivityAuditLogsTool().execute(
        {"source": "system", "staff_name": "Mari", "resource_type": "screening"}, db, admin
    )
    assert sys_logs.success is True
    assert sys_logs.data["total_count"] == 1
    assert sys_logs.data["logs"][0]["staff_name"] == "Mari Muthu"
    assert sys_logs.data["logs"][0]["changes"]["before"]["skills"] == {"excel": "good"}

    crm_logs = await GetActivityAuditLogsTool().execute(
        {"source": "crm", "staff_name": "Rathna"}, db, admin
    )
    assert crm_logs.success is True
    assert crm_logs.data["total_count"] == 1
    assert crm_logs.data["logs"][0]["details"]["new_value"] == "qualified"


@pytest.mark.asyncio
async def test_screening_funnel_and_user_performance_enrichment(seeded_env):
    db = seeded_env["db"]
    admin = seeded_env["admin"]

    funnel = await GetScreeningFunnelTool().execute({}, db, admin)
    assert funnel.success is True
    scr_staff = {x["staff_name"]: x for x in funnel.data["screening_by_staff"]}
    assert scr_staff["Rathna Devi"]["total"] == 1
    assert scr_staff["Mari Muthu"]["total"] == 1
    assert scr_staff["Unattributed (NULL)"]["total"] == 1
    assert len(funnel.data["counseling_by_staff"]) >= 1

    perf = await GetUserPerformanceTool().execute({"name": "Rathna", "days": 30}, db, admin)
    assert perf.success is True
    assert len(perf.data["performance_stats"]) == 1
    row = perf.data["performance_stats"][0]
    assert row["name"] == "Rathna Devi"
    assert row["screenings"] == 1
    assert row["placement_mappings"] == 1
    assert row["leads_assigned"] == 1


@pytest.mark.asyncio
async def test_aggregate_module_field_full_dataset_over_50_rejected(seeded_env):
    """Verify full-dataset aggregation across >50 Rejected screening records without 50-row truncation."""
    db = seeded_env["db"]
    admin = seeded_env["admin"]
    rathna = seeded_env["rathna"]
    mari = seeded_env["mari"]
    gayathri = seeded_env["gayathri"]
    yogasri = seeded_env["yogasri"]

    now = datetime.now(timezone.utc)
    screeners = [rathna, mari, gayathri, yogasri]

    # Build 65 Rejected screening records:
    # - 20 "No Response" (with comment)
    # - 15 "Not Interested" (with comment)
    # - 10 "Working" (with comment)
    # - 8 "Studying" (with comment)
    # - 5 "Domain Specific" (with comment)
    # - 2 "Follow-up Required" (mismatched In Progress reason on Rejected!)
    # - 3 blank reason WITH comment (backfillable)
    # - 2 blank reason WITHOUT comment (both missing)
    plan = (
        [("No Response", "Called twice, no answer")] * 20
        + [("Not Interested", "Found another option")] * 15
        + [("Working", "Already employed")] * 10
        + [("Studying", "Still in final year")] * 8
        + [("Domain Specific", "Wants core engineering")] * 5
        + [("Follow-up Required", "Will call back tomorrow")] * 2
        + [(None, "Candidate busy, asked not to proceed")] * 3
        + [("", "")] * 2
    )
    assert len(plan) == 65

    for idx, (reason, comment) in enumerate(plan):
        cand = Candidate(
            name=f"Rejected Cand {idx}",
            gender="Male" if idx % 2 == 0 else "Female",
            email=f"rej{idx}@example.com",
            phone=f"800000{idx:04d}",
            pincode="560001",
            city="Bengaluru",
            district="Bengaluru Urban",
            state="Karnataka",
        )
        db.add(cand)
        await db.flush()

        screener = screeners[idx % len(screeners)]
        assignee = rathna if idx % 2 == 0 else mari
        db.add(
            CandidateAssignment(
                candidate_id=cand.id,
                user_id=assignee.id,
                assigned_by_id=admin.id,
                assigned_at=now,
            )
        )
        others: dict[str, object] = {"comments": comment}
        if reason is not None:
            others["reason"] = reason
        db.add(
            CandidateScreening(
                candidate_id=cand.id,
                screened_by_id=screener.id,
                status="Rejected",
                consent_status=None,
                skills=None,
                others=others,
            )
        )
    await db.commit()

    # 1. Full-dataset aggregation across all 65 Rejected records
    agg = await AggregateModuleFieldTool().execute(
        {
            "module": "screening",
            "status": "Rejected",
            "group_by": "others.reason",
            "sample_filter_value": "__EMPTY__",
            "limit": 50,
        },
        db,
        admin,
    )
    assert agg.success is True
    data, _ = cap_rows_and_count(agg.data, max_rows=50)
    assert data["total_matching_records"] == 65
    assert data["scanned_records"] == 65
    assert data["scan_capped"] is False
    assert data["missing_or_blank_count"] == 5
    assert data["value_counts"] == {
        "No Response": 20,
        "Not Interested": 15,
        "Working": 10,
        "Studying": 8,
        "Domain Specific": 5,
        "(Blank / Missing)": 5,
        "Follow-up Required": 2,
    }
    assert data["completeness_matrix"] == {
        "both_present": 60,
        "group_present_text_missing": 0,
        "group_missing_text_present": 3,
        "both_missing": 2,
    }
    assert "reason" in data["available_json_keys"]["others"]
    assert "comments" in data["available_json_keys"]["others"]
    assert sum(row["total"] for row in data["by_cross_tab"]) == 65
    assert len(data["sample_records"]) == 5
    assert all(r["group_value"] is None for r in data["sample_records"])
    assert all(r["assigned_to_name"] in ("Rathna Devi", "Mari Muthu") for r in data["sample_records"])

    # 2. Cross-tab by sourcing owner (assigned_to)
    agg_asg = await AggregateModuleFieldTool().execute(
        {
            "module": "screening",
            "status": "Rejected",
            "group_by": "others.reason",
            "cross_tab_by": "assigned_to",
        },
        db,
        admin,
    )
    assert agg_asg.success is True
    asg_labels = {r["group_label"]: r["total"] for r in agg_asg.data["by_cross_tab"]}
    assert asg_labels == {"Rathna Devi": 33, "Mari Muthu": 32}

    # 3. Status-aware audit_module_data on Rejected screening records
    audit = await AuditModuleDataTool().execute(
        {"module": "screening", "status": "Rejected"},
        db,
        admin,
    )
    assert audit.success is True
    iss_counts = audit.data["overall_summary"]["issue_counts"]
    assert iss_counts.get("missing_reason") == 5
    assert iss_counts.get("missing_comments") == 2
    assert iss_counts.get("mismatched_reason_for_rejected_status") == 2
    # Must NOT falsely flag consent/skills on Rejected records
    assert "missing_consent_status" not in iss_counts
    assert "missing_skills" not in iss_counts
    assert "missing_family_details" not in iss_counts

    # 4. list_module_records with dot-path field_filter_path/field_filter_value
    blank_recs = await ListModuleRecordsTool().execute(
        {
            "module": "screening",
            "status": "Rejected",
            "field_filter_path": "others.reason",
            "field_filter_value": "__EMPTY__",
        },
        db,
        admin,
    )
    assert blank_recs.success is True
    assert blank_recs.data["total_count"] == 5
    assert all(r["assigned_to_name"] is not None for r in blank_recs.data["records"])

    # 5. Works on non-screening modules (crm_leads)
    lead_agg = await AggregateModuleFieldTool().execute(
        {"module": "crm_leads", "group_by": "lead_source"},
        db,
        admin,
    )
    assert lead_agg.success is True
    assert lead_agg.data["value_counts"] == {"website": 1}

    # 6. RBAC enforced on aggregate_module_field
    denied = await AggregateModuleFieldTool().execute(
        {"module": "screening", "group_by": "others.reason"},
        db,
        mari,
    )
    assert denied.success is False
    assert denied.error == "RBAC_DENIED"

    # 7. Existing cached tool get_screening_funnel also returns full 65-record reason breakdowns
    funnel = await GetScreeningFunnelTool().execute({}, db, admin)
    assert funnel.success is True
    f_data, _ = cap_rows_and_count(funnel.data, max_rows=50)
    rej_sum = f_data["rejected_reason_summary"]
    assert rej_sum["total_rejected"] == 65
    assert rej_sum["blank_reason_count"] == 5
    assert rej_sum["blank_reason_with_comments"] == 3
    assert rej_sum["blank_reason_no_comments"] == 2
    assert rej_sum["by_reason"] == {
        "No Response": 20,
        "Not Interested": 15,
        "Working": 10,
        "Studying": 8,
        "Domain Specific": 5,
        "(Blank / Missing)": 5,
        "Follow-up Required": 2,
    }
    assert f_data["screening_by_reason"]["Rejected"] == rej_sum["by_reason"]
    assert sum(row["total_rejected"] for row in f_data["rejected_reason_by_staff"]) == 65
    assert sum(row["blank_reason_count"] for row in f_data["rejected_reason_by_staff"]) == 5
    assert "in_progress_reason_by_staff" in f_data


@pytest.mark.asyncio
async def test_mcp_version_and_health_tool_inventory():
    import json

    assert mcp_settings.SERVER_VERSION == "1.5.0"
    resp = await mcp_health()
    body = json.loads(resp.body.decode("utf-8"))
    assert body["version"] == "1.5.0"
    assert body["tool_count"] == 27
    assert "aggregate_module_field" in body["tools"]
    assert "audit_module_data" in body["tools"]
    assert "list_module_records" in body["tools"]
    assert "list_staff_users" in body["tools"]
    assert "get_activity_audit_logs" in body["tools"]


@pytest.mark.asyncio
async def test_completed_and_selected_screening_field_level_completeness(seeded_env):
    """Verify exact field-by-field completeness audit for Completed & Selected screening records."""
    db = seeded_env["db"]
    admin = seeded_env["admin"]
    rathna = seeded_env["rathna"]
    mari = seeded_env["mari"]
    now = datetime.now(timezone.utc)

    # 1. Non-disabled Completed candidate with ALL fields filled (no disability cert required)
    c_nondis_clean = Candidate(
        name="Complete NonDisabled",
        gender="Male",
        email="comp_clean@example.com",
        phone="9111111111",
        pincode="560001",
        city="Bengaluru",
        district="Bengaluru Urban",
        state="Karnataka",
        disability_details={"is_disabled": False},
    )
    # 2. Disabled Completed candidate missing several specific fields,
    #    with resume ONLY in CandidateDocument table (documents_upload.resume is False)
    c_dis_inc = Candidate(
        name="Incomplete Disabled",
        gender="Female",
        email="comp_inc@example.com",
        phone="9222222222",
        pincode="600001",
        city="Chennai",
        district="Chennai",
        state="Tamil Nadu",
        disability_details={"is_disabled": True, "disability_type": "Visual"},
    )
    db.add_all([c_nondis_clean, c_dis_inc])
    await db.flush()

    db.add(
        CandidateDocument(
            candidate_id=c_dis_inc.id,
            document_type="resume",
            document_name="inc_resume.pdf",
            file_path="/uploads/inc_resume.pdf",
            file_size=5000,
            mime_type="application/pdf",
            document_source="candidate",
            is_active=True,
        )
    )
    db.add(
        CandidateScreening(
            candidate_id=c_nondis_clean.id,
            screened_by_id=rathna.id,
            status="Completed",
            consent_status="Accepted",
            consent_at=now,
            skills={"technical_skills": ["Python"], "soft_skills": ["Teamwork"]},
            previous_training={"attended_any_training": False, "is_winvinaya_student": False},
            documents_upload={
                "resume": True,
                "disability_certificate": False,
                "degree_qualification": True,
            },
            family_details=[
                {"name": "Mother", "relation": "Mother", "phone": "9888877777", "occupation": "Teacher"}
            ],
            others={
                "willing_for_training": "Yes",
                "ready_to_relocate_bangalore": False,
                "source_of_info": "NGO Partner",
                "family_annual_income": "180000",
                "comments": "Ready for counseling",
            },
        )
    )
    db.add(
        CandidateScreening(
            candidate_id=c_dis_inc.id,
            screened_by_id=mari.id,
            status="Completed",
            consent_status="Pending",  # consent_pending_not_accepted
            skills={"technical_skills": [], "soft_skills": ["Communication"]},  # missing_technical_skills
            previous_training={
                "attended_any_training": True,
                "training_details": "",  # missing_previous_training_details
                "is_winvinaya_student": True,
                "winvinaya_year": "",  # missing_winvinaya_student_details
                "winvinaya_batch": "",
            },
            documents_upload={
                "resume": False,  # satisfied by CandidateDocument!
                "disability_certificate": False,  # doc_missing_disability_certificate
                "degree_qualification": False,  # doc_missing_degree_qualification
            },
            family_details=[
                {"name": "Father", "relation": "Father", "phone": "12345", "occupation": ""}
            ],
            others={
                # missing willing_for_training (required dynamic field)
                "ready_to_relocate_bangalore": True,
                "source_of_info": "",  # missing_source_of_info
                "family_annual_income": "",  # missing_family_annual_income
                "comments": "",  # missing_comments
            },
        )
    )
    await db.commit()

    # Check audit_module_data(module="screening", status="Completed,Selected")
    audit = await AuditModuleDataTool().execute(
        {"module": "screening", "status": "Completed,Selected"},
        db,
        admin,
    )
    assert audit.success is True
    summary = audit.data["overall_summary"]
    # c1 (Selected, clean), c2 (Selected, incomplete), c_nondis_clean (Completed, clean), c_dis_inc (Completed, incomplete)
    assert summary["total_records"] == 4
    assert summary["clean_records"] == 2
    assert summary["records_with_issues"] == 2
    assert "missing_by_field" in summary
    assert summary["missing_by_field"]["source_of_info"]["missing_count"] == 2
    assert summary["missing_by_field"]["doc_degree_qualification"]["missing_count"] == 2

    flagged = {f["field_snapshot"]["candidate_name"]: f for f in audit.data["flagged_records"]}
    assert "Complete NonDisabled" not in flagged  # disability cert NOT required for non-disabled
    inc_issues = set(flagged["Incomplete Disabled"]["issues"])
    assert "consent_pending_not_accepted" in inc_issues
    assert "missing_technical_skills" in inc_issues
    assert "missing_soft_skills" not in inc_issues
    assert "missing_previous_training_details" in inc_issues
    assert "missing_winvinaya_student_details" in inc_issues
    assert "missing_source_of_info" in inc_issues
    assert "missing_family_annual_income" in inc_issues
    assert "missing_comments" in inc_issues
    assert "family_member_missing_or_invalid_phone" in inc_issues
    assert "family_member_missing_occupation" in inc_issues
    assert "doc_missing_disability_certificate" in inc_issues
    assert "doc_missing_degree_qualification" in inc_issues
    assert "doc_missing_resume" not in inc_issues  # satisfied by active CandidateDocument!
    assert "missing_required_field:willing_for_training" in inc_issues

    # Check already-cached get_screening_funnel tool
    funnel = await GetScreeningFunnelTool().execute({}, db, admin)
    assert funnel.success is True
    f_data, _ = cap_rows_and_count(funnel.data, max_rows=50)
    cs = f_data["completed_selected_completeness"]
    assert cs["total_completed_and_selected"] == 4
    assert cs["fully_complete_count"] == 2
    assert cs["incomplete_count"] == 2
    assert cs["counseling_selected_count"] == 1  # c1 has CandidateCounseling.status == 'selected'
    assert cs["completeness_rate_pct"] == 50.0
    assert "doc_degree_qualification" in cs["missing_by_field"]
    assert "doc_missing_disability_certificate" in cs["issue_counts"]

    cs_staff = {r["staff_name"]: r for r in f_data["completed_selected_completeness_by_staff"]}
    assert cs_staff["Rathna Devi"]["fully_complete_count"] == 2
    assert cs_staff["Rathna Devi"]["incomplete_count"] == 0
    assert cs_staff["Mari Muthu"]["incomplete_count"] == 2


@pytest.mark.asyncio
async def test_unscreened_candidates_full_report_funnel_search_and_audit(seeded_env):
    """Verify full unscreened/not-screened reporting via funnel, search_candidates, and audit tools."""
    db = seeded_env["db"]
    admin = seeded_env["admin"]
    rathna = seeded_env["rathna"]
    mari = seeded_env["mari"]

    now = datetime.now(timezone.utc)
    # Seed 4 unscreened candidates (c1-c4 in seeded_env all have CandidateScreening rows):
    # - u1: assigned to Rathna, registered 45 days ago, assigned 40 days ago
    # - u2: assigned to Mari, registered 3 days ago, assigned 2 days ago
    # - u3: unassigned, registered 60 days ago
    # - u4: unassigned, registered today
    u1 = Candidate(
        name="Unscr Old Assigned",
        gender="Male",
        email="u1@example.com",
        phone="7000000001",
        pincode="560001",
        city="Bengaluru",
        district="Bengaluru Urban",
        state="Karnataka",
        created_at=now - timedelta(days=45),
        updated_at=now - timedelta(days=45),
    )
    u2 = Candidate(
        name="Unscr New Assigned",
        gender="Female",
        email="u2@example.com",
        phone="7000000002",
        pincode="600001",
        city="Chennai",
        district="Chennai",
        state="Tamil Nadu",
        created_at=now - timedelta(days=3),
        updated_at=now - timedelta(days=3),
    )
    u3 = Candidate(
        name="Unscr Old Unassigned",
        gender="Male",
        email="u3@example.com",
        phone="7000000003",
        pincode="500001",
        city="Hyderabad",
        district="Hyderabad",
        state="Telangana",
        created_at=now - timedelta(days=60),
        updated_at=now - timedelta(days=60),
    )
    u4 = Candidate(
        name="Unscr New Unassigned",
        gender="Female",
        email="u4@example.com",
        phone="7000000004",
        pincode="560002",
        city="Mysuru",
        district="Mysuru",
        state="Karnataka",
        created_at=now,
        updated_at=now,
    )
    db.add_all([u1, u2, u3, u4])
    await db.flush()

    db.add_all([
        CandidateAssignment(
            candidate_id=u1.id,
            user_id=rathna.id,
            assigned_by_id=admin.id,
            assigned_at=now - timedelta(days=40),
        ),
        CandidateAssignment(
            candidate_id=u2.id,
            user_id=mari.id,
            assigned_by_id=admin.id,
            assigned_at=now - timedelta(days=2),
        ),
    ])
    await db.commit()

    # 1. Existing cached tool: get_screening_funnel
    funnel = await GetScreeningFunnelTool().execute({}, db, admin)
    assert funnel.success is True
    f_data, _ = cap_rows_and_count(funnel.data, max_rows=50)
    assert f_data["unscreened"] == 4

    us = f_data["unscreened_summary"]
    assert us["total_unscreened"] == 4
    assert us["assigned_count"] == 2
    assert us["unassigned_count"] == 2
    assert us["oldest_registered_at"] is not None
    assert us["newest_registered_at"] is not None
    assert us["age_buckets"]["0_7_days"] == 2
    assert us["age_buckets"]["31_90_days"] == 2
    assert sum(v["total"] for v in us["by_registered_month"].values()) == 4
    assert sum(v["total"] for v in us["by_registered_date"].values()) == 4

    by_staff = {r["staff_name"]: r for r in f_data["unscreened_by_staff"]}
    assert by_staff["Rathna Devi"]["total_unscreened"] == 1
    assert by_staff["Mari Muthu"]["total_unscreened"] == 1
    assert by_staff["Unassigned (No Staff)"]["total_unscreened"] == 2

    # 2. Existing cached tool: search_candidates filtered to not_screened
    sr_asg = await SearchCandidatesTool().execute(
        {"screening_status": "not_screened", "assignment_status": "assigned"},
        db,
        admin,
    )
    assert sr_asg.success is True
    assert sr_asg.data["total_matching"] == 2
    asg_names = {c["name"] for c in sr_asg.data["candidates"]}
    assert asg_names == {"Unscr Old Assigned", "Unscr New Assigned"}
    assert all(c["screening_status"] == "Not Screened" for c in sr_asg.data["candidates"])
    assert all(c["registered_date"] is not None for c in sr_asg.data["candidates"])
    assert all(c["assigned_to_name"] in ("Rathna Devi", "Mari Muthu") for c in sr_asg.data["candidates"])

    sr_unasg = await SearchCandidatesTool().execute(
        {"screening_status": "not_screened", "assignment_status": "unassigned"},
        db,
        admin,
    )
    assert sr_unasg.success is True
    assert sr_unasg.data["total_matching"] == 2
    assert {c["name"] for c in sr_unasg.data["candidates"]} == {"Unscr Old Unassigned", "Unscr New Unassigned"}

    # 3. audit_module_data(module="unscreened_candidates")
    audit = await AuditModuleDataTool().execute({"module": "unscreened_candidates"}, db, admin)
    assert audit.success is True
    assert audit.data["overall_summary"]["total_records"] == 4
    iss = audit.data["overall_summary"]["issue_counts"]
    assert iss["unassigned_no_staff"] == 2
    assert iss["unassigned_waiting_over_30d"] == 1
    assert iss["assigned_not_screened_over_30d"] == 1

    # 4. aggregate_module_field(module="unscreened_candidates") & list_module_records
    agg = await AggregateModuleFieldTool().execute(
        {"module": "unscreened_candidates", "group_by": "registered_month", "cross_tab_by": "staff"},
        db,
        admin,
    )
    assert agg.success is True
    assert agg.data["total_matching_records"] == 4
    assert sum(agg.data["value_counts"].values()) == 4

    list_unasg = await ListModuleRecordsTool().execute(
        {"module": "unscreened_candidates", "status": "unassigned"},
        db,
        admin,
    )
    assert list_unasg.success is True
    assert list_unasg.data["total_count"] == 2
    assert all(r["assignment_status"] == "Unassigned" for r in list_unasg.data["records"])

    # 5. list_module_records(module="candidates", status="Not Screened")
    cand_unscr = await ListModuleRecordsTool().execute(
        {"module": "candidates", "status": "Not Screened"},
        db,
        admin,
    )
    assert cand_unscr.success is True
    assert cand_unscr.data["total_count"] == 4
    assert all(r["screening_status"] == "Not Screened" for r in cand_unscr.data["records"])

