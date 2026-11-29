"""PartnerProfitDistribution — status labels and the embedded payment audit."""

from __future__ import annotations

from datetime import datetime


def _distribution_stub(notes=None, status="draft"):
    from models.partner_profit_distribution import PartnerProfitDistribution

    class Stub:
        partner_id = 7
        period_start = "2026-01-01"
        period_end = "2026-01-31"
        share_percentage = 25
        net_due = 123.5

        status_label = PartnerProfitDistribution.status_label
        payment_audit = PartnerProfitDistribution.payment_audit
        paid_by = PartnerProfitDistribution.paid_by
        paid_at = PartnerProfitDistribution.paid_at
        __repr__ = PartnerProfitDistribution.__repr__

        def __init__(self):
            self.notes = notes
            self.status = status

    return Stub()


class TestPartnerProfitDistributionModel:
    def test_status_label_known_and_unknown(self):
        assert _distribution_stub(status="approved").status_label == "معتمد"
        assert _distribution_stub(status="weird").status_label == "weird"

    def test_repr_includes_period_and_share(self):
        text = repr(_distribution_stub())
        assert "P7" in text and "25%" in text

    def test_payment_audit_without_marker_is_empty(self):
        assert _distribution_stub(notes="just a note").payment_audit == {}
        assert _distribution_stub(notes=None).payment_audit == {}

    def test_payment_audit_parses_pairs_and_skips_malformed(self):
        notes = "paid\nPAYMENT_AUDIT|paid_by=3|paid_at=2026-01-05T10:30:00|malformed"
        audit = _distribution_stub(notes=notes).payment_audit
        assert audit == {"paid_by": "3", "paid_at": "2026-01-05T10:30:00"}

    def test_paid_by_numeric_only(self):
        assert _distribution_stub(notes="\nPAYMENT_AUDIT|paid_by=42").paid_by == 42
        assert _distribution_stub(notes="\nPAYMENT_AUDIT|paid_by=abc").paid_by is None
        assert _distribution_stub().paid_by is None

    def test_paid_at_parses_iso_and_refuses_invalid(self):
        notes = "\nPAYMENT_AUDIT|paid_at=2026-01-05T10:30:00"
        assert _distribution_stub(notes=notes).paid_at == datetime.fromisoformat("2026-01-05T10:30:00")
        assert _distribution_stub(notes="\nPAYMENT_AUDIT|paid_at=not-a-date").paid_at is None
        assert _distribution_stub().paid_at is None
