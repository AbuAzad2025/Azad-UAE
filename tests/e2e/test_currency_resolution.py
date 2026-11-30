"""Tenant base-currency resolution — replaced a stale, un-sliced root test.

The old ``tests/test_all_currency_endpoints_e2e.py`` constructed ORM rows with
hardcoded tenant ids 1/2/3 and expected the model constructor to inject a
currency. Currency is stamped by the service layer now, so the old assertions
were obsolete (10 of 14 failed) and the file never ran in CI. These tests pin
the resolver that services actually call, against a real provisioned tenant.
"""

from __future__ import annotations

from utils.currency_utils import resolve_tenant_base_currency


def test_resolves_from_tenant_row(sample_tenant):
    assert resolve_tenant_base_currency(tenant_id=sample_tenant.id) == "AED"


def test_resolves_from_tenant_instance(sample_tenant):
    assert resolve_tenant_base_currency(tenant=sample_tenant) == "AED"


def test_tracks_changed_tenant_currency(db_session, sample_tenant):
    sample_tenant.base_currency = "USD"
    db_session.flush()
    assert resolve_tenant_base_currency(tenant_id=sample_tenant.id) == "USD"
