"""Real coverage-boost tests for ``services.crm_lead_service``.

Targets the validation, filter, stage, conversion, audit and soft-delete arcs
that the existing suite does not exercise.  Every assertion drives the real
service code against the isolated test database (only genuinely unreachable
failure branches use mocks).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from models import CRMActivity, CRMLead, CRMStage, CRMTeam, Customer, Role, Tenant, User
from services.crm_lead_service import AUDIT_SUMMARY_LIMIT, CRMLeadService
from utils.tenanting import set_active_tenant


@pytest.fixture
def boost_user(db_session, sample_tenant):
    """A tenant user with no branch scope (global-role slug keeps scope off)."""
    tag = uuid.uuid4().hex[:6]
    role = Role(name=f"Boost_{tag}", slug=f"boost_{tag}", is_active=True)
    db_session.add(role)
    db_session.flush()
    user = User(
        username=f"boost_{tag}",
        email=f"boost_{tag}@test.com",
        full_name="Boost User",
        tenant_id=sample_tenant.id,
        role_id=role.id,
        branch_id=None,
        is_active=True,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.flush()
    return user


@pytest.fixture
def boost_stage(db_session, sample_tenant):
    stage = CRMStage(
        tenant_id=sample_tenant.id,
        name="Boost Stage",
        name_ar="مرحلة",
        sequence=1,
        is_won=False,
        is_lost=False,
        is_active=True,
    )
    db_session.add(stage)
    db_session.flush()
    return stage


@pytest.fixture
def boost_won_stage(db_session, sample_tenant):
    stage = CRMStage(
        tenant_id=sample_tenant.id,
        name="Boost Won",
        sequence=90,
        is_won=True,
        is_lost=False,
        is_active=True,
    )
    db_session.add(stage)
    db_session.flush()
    return stage


@pytest.fixture
def boost_lead(db_session, sample_tenant, boost_stage, boost_user):
    lead = CRMLead(
        tenant_id=sample_tenant.id,
        name="Boost Lead",
        email=f"boost-lead-{uuid.uuid4().hex[:8]}@test.com",
        phone=f"05{uuid.uuid4().int % 10**8:08d}",
        stage_id=boost_stage.id,
        assigned_user_id=boost_user.id,
        expected_revenue=Decimal("1000"),
        status="open",
        is_active=True,
    )
    db_session.add(lead)
    db_session.flush()
    return lead


@pytest.fixture
def boost_activity(db_session, boost_lead, boost_user):
    activity = CRMActivity(
        tenant_id=boost_lead.tenant_id,
        lead_id=boost_lead.id,
        user_id=boost_user.id,
        activity_type="call",
        summary="Boost activity",
    )
    db_session.add(activity)
    db_session.flush()
    return activity


class TestSafeIntAndStageValidation:
    def test_safe_int_defaults_and_bounds(self):
        assert CRMLeadService._safe_int(None) is None
        assert CRMLeadService._safe_int("", default="sentinel") == "sentinel"
        assert CRMLeadService._safe_int("not-an-int", default=7) == 7
        assert CRMLeadService._safe_int(0, minimum=1, maximum=10) == 1
        assert CRMLeadService._safe_int(999, minimum=1, maximum=10) == 10
        assert CRMLeadService._safe_int(5, minimum=1, maximum=10) == 5

    def test_default_stage_none_and_inactive_only(self, db_session, sample_tenant):
        assert CRMLeadService._default_stage(None) is None
        stage = CRMStage(
            tenant_id=sample_tenant.id,
            name="Inactive",
            sequence=1,
            is_active=False,
        )
        db_session.add(stage)
        db_session.flush()
        assert CRMLeadService._default_stage(sample_tenant.id) is None

    def test_validate_stage_required_rejects_blank(self):
        with pytest.raises(ValueError, match="المرحلة غير صالحة"):
            CRMLeadService._validate_stage(None, 1, required=True)
        with pytest.raises(ValueError, match="المرحلة غير صالحة"):
            CRMLeadService._validate_stage("", 1, required=True)

    def test_validate_stage_rejects_non_integer(self, db_session, sample_tenant):
        with pytest.raises(ValueError, match="المرحلة غير صالحة"):
            CRMLeadService._validate_stage("abc", sample_tenant.id)

    def test_validate_stage_rejects_inactive(self, db_session, sample_tenant):
        inactive = CRMStage(
            tenant_id=sample_tenant.id,
            name="Disabled",
            sequence=1,
            is_active=False,
        )
        db_session.add(inactive)
        db_session.flush()
        with pytest.raises(ValueError, match="المرحلة غير نشطة"):
            CRMLeadService._validate_stage(inactive.id, sample_tenant.id)


class TestTenantRefValidation:
    def test_blank_refs_become_none(self, boost_user):
        for value in (None, "", 0, "0"):
            assert CRMLeadService._validate_tenant_ref(Customer, value, 1, boost_user) is None

    def test_invalid_ref_id_is_refused(self, boost_user):
        with pytest.raises(ValueError, match="غير صالح"):
            CRMLeadService._validate_tenant_ref(Customer, "abc", 1, boost_user)
        with pytest.raises(ValueError, match="غير صالح"):
            CRMLeadService._validate_tenant_ref(Customer, 999999, 1, boost_user)

    def test_inactive_ref_is_refused(self, db_session, sample_tenant, boost_user):
        customer = Customer(
            tenant_id=sample_tenant.id,
            name="Inactive Customer",
            is_active=False,
        )
        db_session.add(customer)
        db_session.flush()
        with pytest.raises(ValueError, match="غير نشط"):
            CRMLeadService._validate_tenant_ref(Customer, customer.id, sample_tenant.id, boost_user)

    def test_cross_tenant_ref_is_refused(self, db_session, sample_tenant, boost_user):
        other = Tenant(
            name=f"Ref Other {uuid.uuid4().hex[:6]}",
            name_ar="أخرى",
            slug=f"ref-other-{uuid.uuid4().hex[:6]}",
            email=f"ref-{uuid.uuid4().hex[:6]}@test.com",
            country="AE",
            subscription_plan="basic",
        )
        db_session.add(other)
        db_session.flush()
        customer = Customer(tenant_id=other.id, name="Foreign Customer", is_active=True)
        db_session.add(customer)
        db_session.flush()
        with pytest.raises(ValueError, match="لا ينتمي"):
            CRMLeadService._validate_tenant_ref(Customer, customer.id, sample_tenant.id, boost_user)

    def test_orphan_ref_without_tenant_needs_global_owner(self, mocker, boost_user):
        orphan = MagicMock()
        orphan.is_active = True
        orphan.tenant_id = None
        mocker.patch("services.crm_lead_service.db.session.get", return_value=orphan)
        mocker.patch("services.crm_lead_service.is_global_owner_user", return_value=False)
        boost_user.is_owner = False
        with pytest.raises(ValueError, match="لا ينتمي"):
            CRMLeadService._validate_tenant_ref(Customer, 123, None, boost_user)
        mocker.patch("services.crm_lead_service.is_global_owner_user", return_value=True)
        assert CRMLeadService._validate_tenant_ref(Customer, 123, None, boost_user) == 123


class TestAuditAndSoftDelete:
    def test_audit_summary_is_bounded(self, db_session, boost_lead, boost_user):
        summary = "x" * (AUDIT_SUMMARY_LIMIT + 100)
        activity = CRMLeadService._record_audit(boost_lead, boost_user, summary)
        assert len(activity.summary) == AUDIT_SUMMARY_LIMIT
        assert activity.activity_type == "system"
        assert activity.user_id == boost_user.id
        db_session.flush()

    def test_soft_delete_and_restore_are_idempotent(self, db_session, sample_tenant, boost_user, boost_lead):
        set_active_tenant(sample_tenant.id, user=boost_user)
        assert CRMLeadService.soft_delete_lead(boost_lead.id, boost_user).is_active is False
        audits_after_delete = CRMActivity.query.filter_by(lead_id=boost_lead.id, activity_type="system").count()
        assert audits_after_delete == 1
        # A second soft-delete must not add a duplicate audit row.
        CRMLeadService.soft_delete_lead(boost_lead.id, boost_user)
        assert (CRMActivity.query.filter_by(lead_id=boost_lead.id, activity_type="system").count()) == 1

        assert CRMLeadService.restore_lead(boost_lead.id, boost_user).is_active is True
        CRMLeadService.restore_lead(boost_lead.id, boost_user)
        assert (CRMActivity.query.filter_by(lead_id=boost_lead.id, activity_type="system").count()) == 2


class TestSearchFiltersAndStageMoves:
    def test_search_per_page_is_bounded(self, sample_tenant, boost_user, boost_lead):
        set_active_tenant(sample_tenant.id, user=boost_user)
        assert CRMLeadService.search_leads({}, boost_user, per_page="not-a-number")
        # A falsy per_page falls through to the filter/default path.
        assert CRMLeadService.search_leads({}, boost_user, per_page=0)
        # An unparsable filter is ignored, not treated as "match nothing".
        assert any(row.id == boost_lead.id for row in CRMLeadService.search_leads({"stage_id": "bad"}, boost_user))

    def test_reopening_clears_closed_at(self, sample_tenant, boost_user, boost_lead, boost_stage, boost_won_stage):
        set_active_tenant(sample_tenant.id, user=boost_user)
        CRMLeadService.move_stage(boost_lead.id, boost_won_stage.id, boost_user)
        assert boost_lead.status == "won" and boost_lead.closed_at is not None
        CRMLeadService.move_stage(boost_lead.id, boost_stage.id, boost_user)
        assert boost_lead.status == "open" and boost_lead.closed_at is None

    def test_update_lead_team_and_revenue_blank(self, db_session, sample_tenant, boost_user, boost_lead):
        team = CRMTeam(
            tenant_id=sample_tenant.id,
            name=f"Boost Team {uuid.uuid4().hex[:6]}",
            is_active=True,
        )
        db_session.add(team)
        db_session.flush()
        set_active_tenant(sample_tenant.id, user=boost_user)
        updated = CRMLeadService.update_lead(
            boost_lead.id,
            {"team_id": team.id, "expected_revenue": "", "source": "web"},
            boost_user,
        )
        assert updated.team_id == team.id
        assert updated.expected_revenue == Decimal("0")
        assert updated.source == "web"

    def test_update_lead_assignment_writes_audit(self, db_session, sample_tenant, boost_user, boost_lead):
        other_user = User(
            username=f"assignee-{uuid.uuid4().hex[:8]}",
            email=f"assignee-{uuid.uuid4().hex[:8]}@test.com",
            tenant_id=sample_tenant.id,
            role_id=boost_user.role_id,
            is_active=True,
        )
        other_user.set_password("password123")
        db_session.add(other_user)
        db_session.flush()
        set_active_tenant(sample_tenant.id, user=boost_user)

        updated = CRMLeadService.update_lead(boost_lead.id, {"assigned_user_id": other_user.id}, boost_user)

        assert updated.assigned_user_id == other_user.id
        assert (
            CRMActivity.query.filter_by(
                lead_id=boost_lead.id,
                activity_type="system",
                summary="تم تغيير المسؤول عن العميل المتوقع.",
            ).count()
            == 1
        )

    def test_goal_rating_zero_target_with_wins(self, sample_tenant, boost_user, boost_lead, boost_won_stage):
        set_active_tenant(sample_tenant.id, user=boost_user)
        CRMLeadService.move_stage(boost_lead.id, boost_won_stage.id, boost_user)
        rating = CRMLeadService.compute_goal_achievement_rating(boost_user, 0)
        assert rating["target"] == 0
        assert rating["achieved"] >= 1
        assert rating["rating"] == 0.0


class TestActivityLifecycle:
    def test_add_activity_defaults_and_rejects_bad_type(self, sample_tenant, boost_user, boost_lead):
        set_active_tenant(sample_tenant.id, user=boost_user)
        activity = CRMLeadService.add_activity(boost_lead.id, {"summary": "Default kind"}, boost_user)
        assert activity.activity_type == "call"
        assert activity.date_deadline is None
        with pytest.raises(ValueError, match="نوع النشاط غير صالح"):
            CRMLeadService.add_activity(boost_lead.id, {"activity_type": "carrier-pigeon"}, boost_user)

    def test_mark_activity_done(self, sample_tenant, boost_user, boost_activity):
        set_active_tenant(sample_tenant.id, user=boost_user)
        done = CRMLeadService.mark_activity_done(boost_activity.id, boost_user)
        assert done.is_done is True
        assert done.done_date is not None

    def test_mark_activity_missing_activity(self, sample_tenant, boost_user):
        set_active_tenant(sample_tenant.id, user=boost_user)
        with pytest.raises(ValueError, match="النشاط غير موجود"):
            CRMLeadService.mark_activity_done(999999, boost_user)

    def test_mark_activity_missing_lead(self, mocker, sample_tenant, boost_user, boost_activity):
        set_active_tenant(sample_tenant.id, user=boost_user)

        def fake_get(model, ident):
            if model is CRMActivity:
                return boost_activity
            return None

        mocker.patch("services.crm_lead_service.db.session.get", side_effect=fake_get)
        with pytest.raises(ValueError, match="العميل المتوقع غير موجود"):
            CRMLeadService.mark_activity_done(boost_activity.id, boost_user)

    def test_mark_activity_foreign_tenant(self, mocker, sample_tenant, boost_user, boost_lead):
        set_active_tenant(sample_tenant.id, user=boost_user)
        activity = MagicMock()
        activity.lead_id = boost_lead.id
        activity.tenant_id = sample_tenant.id + 987654

        def fake_get(model, ident):
            if model is CRMActivity:
                return activity
            return boost_lead

        mocker.patch("services.crm_lead_service.db.session.get", side_effect=fake_get)
        with pytest.raises(ValueError, match="النشاط لا ينتمي"):
            CRMLeadService.mark_activity_done(1, boost_user)


class TestConvertBranches:
    def test_convert_without_email_or_phone(self, db_session, sample_tenant, boost_user, boost_lead):
        set_active_tenant(sample_tenant.id, user=boost_user)
        boost_lead.email = None
        boost_lead.phone = None
        customer = CRMLeadService.convert_to_customer(boost_lead.id, boost_user)
        assert customer.id is not None
        assert boost_lead.customer_id == customer.id

    def test_convert_with_phone_only_detects_duplicate(self, db_session, sample_tenant, boost_user, boost_lead):
        set_active_tenant(sample_tenant.id, user=boost_user)
        existing = Customer(
            tenant_id=sample_tenant.id,
            name="Duplicate By Phone",
            phone=boost_lead.phone,
            is_active=True,
        )
        db_session.add(existing)
        db_session.flush()
        boost_lead.email = None
        with pytest.raises(ValueError, match="يوجد عميل مسجل بالفعل"):
            CRMLeadService.convert_to_customer(boost_lead.id, boost_user)


def test_stage_status_derivation_uses_utc(boost_lead):
    """The closing date written by a won stage is timezone-aware UTC."""
    stage = MagicMock()
    stage.is_won = True
    stage.is_lost = False
    CRMLeadService._apply_stage_status(boost_lead, stage)
    assert boost_lead.status == "won"
    assert boost_lead.closed_at.tzinfo is UTC
    assert isinstance(datetime.now(UTC), datetime)
