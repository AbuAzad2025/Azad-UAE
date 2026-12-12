import json
import logging
from datetime import UTC, datetime
from typing import Any

from extensions import db


class _FernetStub:
    """Dummy Fernet when cryptography is not installed."""

    def __init__(self, key: bytes):
        raise RuntimeError("cryptography module not installed")

    def encrypt(self, data: bytes) -> bytes:
        raise RuntimeError("cryptography module not installed")

    def decrypt(self, token: bytes) -> bytes:
        raise RuntimeError("cryptography module not installed")


Fernet: Any
try:
    from cryptography.fernet import Fernet

    HAS_CRYPTO = True
except ImportError:
    Fernet = _FernetStub
    HAS_CRYPTO = False


class CardPayment(db.Model):
    """
    معلومات الدفع بالبطاقات - محفوظة بشكل آمن ومشفر
    """

    __tablename__ = "card_payments"
    __table_args__ = (
        db.UniqueConstraint("tenant_id", "transaction_id", name="uq_card_payments_tenant_transaction"),
        db.Index("ix_card_payments_tenant_status", "tenant_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )

    # معلومات العميل
    customer_name = db.Column(db.String(200), nullable=False)
    customer_email = db.Column(db.String(200))
    customer_phone = db.Column(db.String(50))

    # معلومات المشترية/التبرع
    transaction_type = db.Column(db.String(20), nullable=False)  # purchase, donation
    package = db.Column(db.String(50))  # للمشتريات
    amount = db.Column(db.Numeric(15, 3), nullable=False)  # matches migration precision

    # معلومات البطاقة (مشفرة)
    card_last_4 = db.Column(db.String(4))  # آخر 4 أرقام فقط (غير مشفرة)
    card_type = db.Column(db.String(20))  # Visa, Mastercard, Amex
    card_bin = db.Column(db.String(6))  # أول 6 أرقام (BIN)

    # بيانات مشفرة (لا تُحفظ إلا إذا ضروري جداً)
    encrypted_data = db.Column(db.LargeBinary)  # بيانات مشفرة إضافية (Fernet)

    # معلومات المعاملة
    transaction_id = db.Column(db.String(200), unique=True, index=True)
    payment_gateway = db.Column(db.String(50))  # stripe, paypal, etc
    gateway_response = db.Column(db.Text)  # JSON response

    # الحالة
    status = db.Column(db.String(20), default="pending", index=True)  # pending, completed, failed, refunded

    # معلومات الأمان
    ip_address = db.Column(db.String(50))
    user_agent = db.Column(db.String(500))
    country_code = db.Column(db.String(10))

    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )
    completed_at = db.Column(db.DateTime(timezone=True))
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    # ملاحظات
    notes = db.Column(db.Text)
    admin_notes = db.Column(db.Text)

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<CardPayment {self.card_type} ****{self.card_last_4} - ${self.amount}>"

    def get_card_display(self):
        """عرض معلومات البطاقة بشكل آمن"""
        return f"{self.card_type or 'Card'} ****{self.card_last_4}"

    def encrypt_card_data(self, card_number: str, cvv: str, expiry: str, cipher: Any = None) -> bool:
        """تشفير بيانات البطاقة باستخدام Fernet. يتطلب cipher من CardEncryptionService."""
        if cipher is None:
            raise ValueError("cipher is required to encrypt card data")
        try:
            payload = json.dumps(
                {
                    "card_number": card_number,
                    "cvv": cvv,
                    "expiry": expiry,
                }
            )
            self.encrypted_data = cipher.encrypt(payload)

            self.card_last_4 = card_number[-4:] if len(card_number) >= 4 else card_number

            if card_number.startswith("4"):
                self.card_type = "Visa"
            elif card_number.startswith(("51", "52", "53", "54", "55")):
                self.card_type = "Mastercard"
            elif card_number.startswith(("34", "37")):
                self.card_type = "Amex"
            else:
                self.card_type = "Unknown"

            self.card_bin = card_number[:6] if len(card_number) >= 6 else None
            return True
        except Exception:
            logging.getLogger(__name__).warning("Card data encryption failed", exc_info=True)
            return False

    def decrypt_card_data(self, cipher: Any = None) -> dict[str, Any] | None:
        """فك تشفير بيانات البطاقة — يعيد None إذا لم يتوفر cipher"""
        try:
            if not self.encrypted_data or cipher is None:
                return None
            raw: str = cipher.decrypt(self.encrypted_data)
            data = json.loads(raw)
            return {
                "card_number": data.get("card_number"),
                "cvv": data.get("cvv"),
                "expiry": data.get("expiry"),
                "display": f"{self.card_type} {data.get('card_number', '')[:4]}****{self.card_last_4}",
            }
        except Exception:
            logging.getLogger(__name__).warning("Card data decryption failed", exc_info=True)
            return None

    def to_dict(self, cipher: Any = None) -> dict[str, Any]:
        """تحويل إلى dictionary. يتضمن البيانات المشفرة فقط عند توفر cipher."""
        data = {
            "id": self.id,
            "customer_name": self.customer_name,
            "customer_email": self.customer_email,
            "transaction_type": self.transaction_type,
            "package": self.package,
            "amount": float(self.amount) if self.amount else 0,
            "card_display": self.get_card_display(),
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

        if cipher is not None:
            decrypted = self.decrypt_card_data(cipher)
            if decrypted:
                data["decrypted"] = decrypted

        return data

    @staticmethod
    def get_total_card_payments():
        """إجمالي الدفع بالبطاقات"""
        result = db.session.query(db.func.sum(CardPayment.amount)).filter_by(status="completed").scalar()
        return float(result) if result else 0

    @staticmethod
    def get_card_stats():
        """إحصائيات حسب نوع البطاقة"""
        result = (
            db.session.query(
                CardPayment.card_type,
                db.func.count(CardPayment.id).label("count"),
                db.func.sum(CardPayment.amount).label("total"),
            )
            .filter_by(status="completed")
            .group_by(CardPayment.card_type)
            .all()
        )

        return [
            {
                "type": row.card_type,
                "count": row.count,
                "total": float(row.total) if row.total else 0,
            }
            for row in result
        ]
