import hashlib
from datetime import UTC, datetime

from flask import request

from extensions import db


def generate_device_fingerprint() -> str:
    components = [
        request.headers.get("User-Agent", ""),
        request.headers.get("Accept-Language", ""),
        request.headers.get("Accept-Encoding", ""),
        str(request.headers.get("Sec-Ch-Ua-Platform", "")),
    ]

    fingerprint_string = "|".join(components)
    return hashlib.sha256(fingerprint_string.encode()).hexdigest()[:16]


def track_login_attempt(username: str, success: bool, ip_address: str):
    from models import User

    user = User.query.filter_by(username=username).first()

    if user:
        if success:
            user.login_attempts = 0
            user.last_login = datetime.now(UTC)
        else:
            user.login_attempts = (user.login_attempts or 0) + 1

            if user.login_attempts >= 5:
                from datetime import timedelta

                user.locked_until = datetime.now(UTC) + timedelta(minutes=15)

        db.session.flush()


def get_security_events(user_id: int | None = None, days: int = 30):
    from datetime import timedelta

    from models import AuditLog

    since = datetime.now(UTC) - timedelta(days=days)

    query = AuditLog.query.filter(AuditLog.created_at >= since)

    if user_id:
        query = query.filter_by(user_id=user_id)

    query = query.filter(AuditLog.action.in_(["login", "logout", "delete", "update"])).order_by(
        AuditLog.created_at.desc()
    )

    return query.limit(100).all()
