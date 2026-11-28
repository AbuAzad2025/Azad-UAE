import logging
import os
import secrets

logger = logging.getLogger(__name__)


def _write_private_file(path: str, content: str) -> None:
    """Create/overwrite a secret file with owner-only (0600) permissions.

    ``open(path, 'w')`` creates with the process umask, which is commonly 0644
    on a shared host — a generated signing/encryption key would then be
    readable by every local user. Create with an explicit mode and re-assert
    it after the write (existing files keep their original mode on open).
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    flags |= no_follow
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    try:
        os.chmod(path, 0o600)
    except OSError:
        # Windows ignores POSIX mode bits; the write itself still succeeded.
        logger.debug("Could not chmod secret file %s", path, exc_info=True)


def ensure_secret_key(instance_dir: str, env_value: str | None = None) -> str:
    key = (env_value or "").strip() or None
    if key:
        return key
    secret_file = os.path.join(instance_dir, "secret_key")
    if os.path.exists(secret_file):
        try:
            with open(secret_file, encoding="utf-8") as f:
                key = (f.read() or "").strip() or None
        except Exception:
            key = None
    if not key:
        key = secrets.token_hex(32)
        try:
            os.makedirs(instance_dir, exist_ok=True)
            _write_private_file(secret_file, key)
        except Exception:
            logger.warning(
                "Failed to persist generated SECRET_KEY to %s",
                secret_file,
                exc_info=True,
            )
        logger.info("[Dev] SECRET_KEY generated for development")
    return key


def ensure_card_encryption_key(instance_dir: str, env_value: str | None = None) -> str:
    key = (env_value or "").strip() or None
    if key:
        return key
    key_path = os.path.join(instance_dir, ".card_encryption_key")
    try:
        if os.path.exists(key_path):
            with open(key_path, encoding="utf-8") as f:
                key = (f.read() or "").strip() or None
    except Exception:
        key = None
    if not key:
        key = secrets.token_hex(32)
        try:
            os.makedirs(instance_dir, exist_ok=True)
            _write_private_file(key_path, key)
        except Exception:
            logger.warning(
                "Failed to persist generated card encryption key to %s",
                key_path,
                exc_info=True,
            )
    return key


def bootstrap_keys(app, instance_dir: str | None = None) -> None:
    if instance_dir is None:
        instance_dir = str(
            os.path.join(
                os.path.abspath(os.path.dirname(os.path.dirname(__file__))),
                "instance",
            )
        )
    current_secret = app.config.get("SECRET_KEY")
    app.config["SECRET_KEY"] = ensure_secret_key(
        instance_dir, str(current_secret) if current_secret is not None else None
    )
    current_card = app.config.get("CARD_ENCRYPTION_KEY")
    app.config["CARD_ENCRYPTION_KEY"] = ensure_card_encryption_key(
        instance_dir, str(current_card) if current_card is not None else None
    )
