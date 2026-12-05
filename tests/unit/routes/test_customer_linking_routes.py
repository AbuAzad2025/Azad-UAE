"""Optional customer-linking routes: registration + guards (no financial effect).

Full persisted-record integration coverage lives in
tests/unit/services/test_customer_linking_service.py; this pins the HTTP wiring.
"""

from __future__ import annotations


def _rules(app):
    return [(r.endpoint, r.rule, tuple(sorted(r.methods - {"HEAD", "OPTIONS"}))) for r in app.url_map.iter_rules()]


def test_supplier_linking_routes_registered(app):
    rules = _rules(app)
    assert ("suppliers.link_customer", "/suppliers/<int:id>/link-customer", ("POST",)) in rules
    assert ("suppliers.create_linked_customer", "/suppliers/<int:id>/create-linked-customer", ("POST",)) in rules
    assert ("suppliers.unlink_customer", "/suppliers/<int:id>/unlink-customer", ("POST",)) in rules


def test_partner_identity_linking_routes_registered(app):
    rules = _rules(app)
    # Separate namespace so it cannot collide with commission partners.link_customer
    assert ("partners.link_identity_customer", "/partners/<int:id>/link-identity-customer", ("POST",)) in rules
    assert (
        "partners.create_linked_identity_customer",
        "/partners/<int:id>/create-linked-identity-customer",
        ("POST",),
    ) in rules
    assert ("partners.unlink_identity_customer", "/partners/<int:id>/unlink-identity-customer", ("POST",)) in rules
    # Existing commission routes remain intact and are NOT shadowed
    assert any(endpoint == "partners.link_customer" for endpoint, _rule, _m in rules)


def test_unauthenticated_supplier_link_rejected(client):
    resp = client.post("/suppliers/1/link-customer", data={"customer_id": 1})
    assert resp.status_code in (301, 302, 308, 401, 403)
    assert resp.status_code != 500


def test_unauthenticated_partner_link_rejected(client):
    resp = client.post("/partners/1/link-identity-customer", data={"customer_id": 1})
    assert resp.status_code in (301, 302, 308, 401, 403)
    assert resp.status_code != 500
