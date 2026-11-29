"""Focused coverage for routes/cheques.py uncovered branches.

Targets the two branch-scope refusals in edit() (out-of-scope customer 459 and
supplier 465), the outgoing-cheque field branch (550-560), and the lifecycle
handlers named in the coverage brief: cancel, clear, bounce and archive.

Reuses ``_cheque_patches`` and the client/mock builders from the existing
cheques route coverage suite so the route boundary is prepared identically.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.routes.test_cheques_routes import _cheque_patches, _mock_cheque


@pytest.fixture
def cheques_client(app_factory, bypass_permission_auth):
    from routes.cheques import cheques_bp

    return app_factory(cheques_bp).test_client()


@pytest.fixture
def cheques_admin_client(app_factory, bypass_admin_auth):
    from routes.cheques import cheques_bp

    return app_factory(cheques_bp).test_client()


@pytest.fixture(autouse=True)
def _patch_db(mock_db):
    pass


def _no_posted_gl():
    query = MagicMock()
    query.filter.return_value.first.return_value = None
    return query


def _flashes(client):
    with client.session_transaction() as session:
        return [entry[1] for entry in session.get("_flashes", [])]


class TestEditScopeRefusals:
    def test_out_of_scope_customer_is_refused(self, cheques_client):
        cheque = _mock_cheque()
        with _cheque_patches(cheque=cheque):
            resp = cheques_client.post(
                "/cheques/1/edit",
                data={
                    "cheque_type": "incoming",
                    "customer_id": "7",
                    "amount": "100",
                    "issue_date": "2026-01-01",
                    "due_date": "2026-02-01",
                },
                follow_redirects=False,
            )
        assert resp.status_code == 200
        assert any("خارج نطاق الفرع" in message for message in _flashes(cheques_client))
        assert cheque.cheque_type == "incoming"

    def test_out_of_scope_supplier_is_refused(self, cheques_client):
        cheque = _mock_cheque()
        cheque.supplier_id = None
        with _cheque_patches(cheque=cheque):
            resp = cheques_client.post(
                "/cheques/1/edit",
                data={
                    "cheque_type": "outgoing",
                    "supplier_id": "8",
                    "amount": "100",
                    "issue_date": "2026-01-01",
                    "due_date": "2026-02-01",
                },
                follow_redirects=False,
            )
        assert resp.status_code == 200
        assert any("خارج نطاق الفرع" in message for message in _flashes(cheques_client))
        assert cheque.supplier_id is None


class TestEditOutgoingBranch:
    def test_outgoing_cheque_sets_payee_and_supplier(self, cheques_client):
        cheque = _mock_cheque(cheque_type="incoming")
        supplier = MagicMock()
        with (
            _cheque_patches(cheque=cheque),
            patch(
                "routes.cheques._scoped_suppliers_query",
                return_value=MagicMock(
                    filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=supplier)))
                ),
            ),
            patch("models.GLJournalEntry.query", _no_posted_gl()),
            patch("routes.cheques.calculate_amount_aed") as calculate,
        ):
            resp = cheques_client.post(
                "/cheques/1/edit",
                data={
                    "cheque_type": "outgoing",
                    "payee_name": "  Supplier Name  ",
                    "supplier_id": "3",
                    "amount": "250",
                    "issue_date": "2026-01-01",
                    "due_date": "2026-02-01",
                },
                follow_redirects=False,
            )
        assert resp.status_code == 302
        assert cheque.cheque_type == "outgoing"
        assert cheque.payee_name == "Supplier Name"
        assert cheque.supplier_id == 3
        assert cheque.drawer_name is None
        assert cheque.drawer_id_number is None
        assert cheque.customer_id is None
        calculate.assert_called_once_with(cheque)


class TestChequeLifecycle:
    def test_cancel_cleared_cheque_is_refused(self, cheques_admin_client):
        cheque = _mock_cheque(status="cleared")
        with (
            _cheque_patches(cheque=cheque),
            patch("routes.cheques.process_cheque_cancel") as cancel,
        ):
            resp = cheques_admin_client.post("/cheques/1/cancel", follow_redirects=False)
        assert resp.status_code == 302
        cancel.assert_not_called()
        assert any("إلغاء" in message for message in _flashes(cheques_admin_client))

    def test_clear_processes_and_audits(self, cheques_client):
        cheque = _mock_cheque(currency_gain_loss=Decimal("0"))
        with (
            _cheque_patches(cheque=cheque),
            patch("routes.cheques.process_cheque_clear") as clear,
        ):
            resp = cheques_client.post(
                "/cheques/1/clear",
                data={"clearance_date": "2026-02-01"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        clear.assert_called_once()
        assert clear.call_args.args[0] is cheque

    def test_bounce_processes_with_reason(self, cheques_client):
        cheque = _mock_cheque()
        with (
            _cheque_patches(cheque=cheque),
            patch("routes.cheques.process_cheque_bounce") as bounce,
        ):
            resp = cheques_client.post(
                "/cheques/1/bounce",
                data={"bounce_reason": "insufficient funds", "bounce_details": "bank returned"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        bounce.assert_called_once()
        assert "insufficient funds" in bounce.call_args.args[1]
        assert "bank returned" in bounce.call_args.args[1]

    def test_archive_of_linked_cheque(self, cheques_admin_client):
        cheque = _mock_cheque(status="deposited", receipt_id=5)
        with _cheque_patches(cheque=cheque):
            resp = cheques_admin_client.post("/cheques/1/delete", follow_redirects=False)
        assert resp.status_code == 302
        cheque.archive.assert_called_once()
