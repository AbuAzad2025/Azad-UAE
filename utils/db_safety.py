"""
Database Transaction Safety Utilities
Ensures all multi-step financial operations are atomic.
"""

import contextvars
import functools
import logging
import random
import time
from contextlib import contextmanager

from extensions import db

logger = logging.getLogger(__name__)

MAX_LOCK_RETRIES = 3

_MAX_LOCK_RETRIES = 5
_BASE_LOCK_RETRY_DELAY = 0.02  # 20ms base delay

# Nesting depth of active ``atomic_transaction`` blocks. A ContextVar keeps the
# counter per thread/task: two concurrent requests (or two Celery tasks) must
# never mistake each other's boundary for their own and hand a savepoint to the
# wrong caller. 0 means no boundary is active, so the next call owns the real
# commit; >0 means an outer caller owns it and the inner call gets a savepoint.
_txn_depth: contextvars.ContextVar[int] = contextvars.ContextVar("azad_atomic_txn_depth", default=0)


class NestedTransactionError(RuntimeError):
    """Raised when a session-ending helper is called inside an active boundary.

    A helper that commits or rolls back while ``atomic_transaction`` is active
    would end the *outer* caller's transaction. That is the T-01 defect; it must
    be loud rather than a silent commit/rollback.
    """


def _guard_not_nested(helper_name: str) -> None:
    depth = _txn_depth.get()
    if depth > 0:
        raise NestedTransactionError(
            f"{helper_name}() cannot be called inside atomic_transaction() "
            f"(depth={depth}); the outer caller owns the commit boundary"
        )


def lock_row_for_update(model, pk, *, label=None, populate_existing=True):
    """Re-read one row under ``SELECT ... FOR UPDATE NOWAIT`` and return it.

    Money accumulators on Customer / Supplier / Partner are read-modify-write
    targets: ``balance = (balance or 0) - amount``. Under PostgreSQL READ
    COMMITTED two concurrent transactions both read the old value and both
    write the decremented one, so one transaction's movement is lost forever -
    the ledger and the sub-ledger then disagree permanently.

    The lock is taken here, inside the accumulator, rather than at each call
    site, so no caller can forget it. ``populate_existing`` refreshes the
    identity-mapped instance, so the caller keeps working with its own object
    and reads the freshly locked value.

    Uses a savepoint per attempt so lock contention does not roll back the
    caller's transaction. On deadlock (which aborts the subtransaction),
    the savepoint rolls back the failed attempt but keeps the main transaction
    alive. Retries with exponential backoff + jitter to reduce contention.
    This prevents deadlocks on shared rows (e.g., walk-in customer in POS).
    """
    from sqlalchemy.exc import OperationalError

    query = db.session.query(model).filter(model.id == pk)
    if populate_existing:
        query = query.populate_existing()

    target = label or f"{model.__name__}({pk})"
    for attempt in range(1, _MAX_LOCK_RETRIES + 1):
        savepoint = db.session.begin_nested()
        try:
            row = query.with_for_update(of=model, nowait=True).first()
            savepoint.commit()
            if row is None:
                raise LookupError(f"{target} not found")
            return row
        except LookupError:
            savepoint.rollback()
            raise
        except OperationalError as e:
            savepoint.rollback()
            # Check if it's a lock-not-available error (PostgreSQL error code 55P03)
            # or a deadlock detected error (PostgreSQL error code 40P01)
            is_lock_error = (
                getattr(e, "pgcode", None) in ("55P03", "40P01")
                or "could not obtain lock" in str(e).lower()
                or "deadlock detected" in str(e).lower()
            )
            if not is_lock_error:
                # Re-raise non-lock errors immediately
                raise
            if attempt == _MAX_LOCK_RETRIES:
                logger.critical(
                    "Row lock acquisition failed after %d attempts for %s - aborting "
                    "to prevent a lost update on a money accumulator.",
                    _MAX_LOCK_RETRIES,
                    target,
                )
                raise
            logger.warning(
                "Lock contention on %s (attempt %d/%d) - retrying after backoff.",
                target,
                attempt,
                _MAX_LOCK_RETRIES,
            )
            # Exponential backoff with jitter: 20ms, 40ms, 80ms, 160ms, 320ms + random 0-20ms
            delay = _BASE_LOCK_RETRY_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 0.02)  # nosec B311
            time.sleep(delay)
    raise RuntimeError(f"Failed to acquire row lock for {target}")  # pragma: no cover


@contextmanager
def atomic_transaction(description: str = "unnamed"):
    """Run a block as one atomic unit of work.

    Depth 0 (the outermost call) owns the real transaction boundary: normal
    exit commits, an exception rolls the whole session back and re-raises.

    A nested call (depth > 0) does **not** own the boundary. It opens a
    SAVEPOINT with ``db.session.begin_nested()``: normal exit releases the
    savepoint (``savepoint.commit()``) and an exception rolls back to it
    (``savepoint.rollback()``). The inner step is still atomic, but the outer
    caller's pending work is never committed or discarded by the inner call.
    This makes helpers that wrap themselves in ``atomic_transaction`` safe to
    call from a service or route that already opened one (T-01).

    The public signature and ``flush()`` semantics are unchanged: callers still
    flush where they need the database to assign ids, and this helper only
    decides *where the boundary is*.
    """
    depth = _txn_depth.get()
    token = _txn_depth.set(depth + 1)
    try:
        if depth == 0:
            try:
                yield
                db.session.commit()
                logger.debug("Transaction committed: %s", description)
            except Exception as e:
                db.session.rollback()
                logger.error("Transaction rolled back: %s — %s", description, e)
                raise
        else:
            savepoint = db.session.begin_nested()
            try:
                yield
            except Exception as e:
                savepoint.rollback()
                logger.error("Nested transaction rolled back (savepoint): %s — %s", description, e)
                raise
            else:
                # Only release a savepoint that is still open. Rolling back a
                # savepoint whose release just failed would mask the real error
                # with "no such savepoint".
                savepoint.commit()
                logger.debug("Nested transaction committed (savepoint): %s", description)
    finally:
        # Reset in the same context the token was created in. Without this a
        # caught inner failure would leave depth > 0, turn the next independent
        # call into a savepoint, and silently stop committing its work.
        _txn_depth.reset(token)


# SQLSTATEs PostgreSQL raises when it aborts a transaction but the work is
# safe to replay: 40P01 deadlock victim, 40001 serialization failure.
_TRANSIENT_TRANSACTION_SQLSTATES = frozenset({"40P01", "40001"})


def _sqlstate_of(exc: BaseException) -> str | None:
    """Return the PostgreSQL SQLSTATE carried by ``exc`` or its DBAPI cause."""
    for candidate in (exc, getattr(exc, "orig", None)):
        if candidate is None:
            continue
        code = getattr(candidate, "pgcode", None) or getattr(candidate, "sqlstate", None)
        if code:
            return str(code)
    return None


def _is_transient_transaction_error(exc: BaseException) -> bool:
    """True when ``exc`` aborted the transaction but replaying it is safe.

    Only deadlocks and serialization failures qualify. A lock-not-available
    error (55P03) is not included: it is handled where the lock is taken, and
    retrying it here would replay unrelated work.
    """
    if _sqlstate_of(exc) in _TRANSIENT_TRANSACTION_SQLSTATES:
        return True
    text = str(exc).lower()
    return "deadlock detected" in text or "could not serialize access" in text


def retry_transaction(
    description: str,
    *,
    max_attempts: int = 4,
    base_delay: float = 0.05,
    max_delay: float = 1.0,
):
    """Retry a service function as one transaction step on 40P01/40001.

    PostgreSQL resolves a deadlock by aborting one victim; the loser's work is
    gone but nothing is corrupt, so replaying the unit of work is the correct
    recovery. The retry must wrap the whole unit, not one statement: a row lock
    taken after the failed statement cannot see the transaction state the unit
    started from.

    When the caller already owns a transaction (the normal service case) each
    attempt runs inside its own SAVEPOINT, so ``ROLLBACK TO SAVEPOINT`` releases
    everything the failed attempt did (including the FK KEY SHARE locks taken
    by its INSERTs) while the caller's earlier work survives. Outside a
    transaction there is no boundary to replay safely, so the function runs
    once and is not retried.
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            session = db.session()
            if not session.in_transaction():
                return func(*args, **kwargs)
            for attempt in range(1, max_attempts + 1):
                savepoint = db.session.begin_nested()
                try:
                    result = func(*args, **kwargs)
                except Exception as exc:
                    savepoint.rollback()
                    if attempt >= max_attempts or not _is_transient_transaction_error(exc):
                        raise
                    delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
                    delay += random.uniform(0, delay)  # nosec B311 - jitter only
                    logger.warning(
                        "Transient transaction conflict in %s (attempt %d/%d) - retrying in %.3fs",
                        description,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                else:
                    savepoint.commit()
                    return result
            raise RuntimeError(f"Transaction retry exhausted for {description}")  # pragma: no cover

        return wrapper

    return decorator


def release_session(description: str = "unnamed") -> bool:
    """End the current transaction and return the session to a usable state.

    This is not an atomicity rollback and must not be used to undo work. It
    exists because a statement that errored earlier leaves PostgreSQL refusing
    every later command on that connection until the aborted transaction is
    cleared, which makes each subsequent query fail with InFailedSqlTransaction
    and hides the original error behind a cascade of noise.

    Bootstrap code needs exactly this after a best-effort repair step: discard
    the possibly-aborted transaction, keep everything already committed, and
    carry on. Use atomic_transaction() for anything where losing the work on
    failure would be wrong.

    Returns True if a transaction was actually ended, False if there was nothing
    to clear or the session refused.

    Raises NestedTransactionError inside atomic_transaction(): discarding the
    session there would roll back the outer caller's work.
    """
    _guard_not_nested("release_session")
    try:
        # db.session is a scoped_session proxy, so the Session API is behind the
        # call: db.session() returns the underlying Session, which is what has
        # in_transaction()/rollback(). Reaching through the proxy instead is
        # what the type checker flagged here.
        session = db.session()
        if not session.in_transaction():
            return False
        session.rollback()
        logger.debug("Session released: %s", description)
        return True
    except Exception as e:
        logger.error("Session release failed: %s — %s", description, e)
        return False


def safe_commit(description: str = "unnamed"):
    """
    Safe commit with automatic rollback on failure.
    Returns True on success, False on failure.

    There are no production callers of this helper; it is kept for callers that
    want a boolean result. Raises NestedTransactionError inside
    atomic_transaction(), because committing (or rolling back on failure) there
    would end the outer caller's transaction instead of its own step.
    """
    _guard_not_nested("safe_commit")
    try:
        db.session.commit()
        return True
    except Exception as e:
        db.session.rollback()
        logger.error(f"Commit failed: {description} — {e}")
        return False
