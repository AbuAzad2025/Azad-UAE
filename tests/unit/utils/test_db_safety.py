"""Transaction-boundary behaviour of ``utils.db_safety``.

T-01: a helper that opens ``atomic_transaction`` inside a caller that already
opened one used to commit (or roll back) the *caller's* transaction. These tests
pin both the control flow (which session method is called at which depth) and
the real PostgreSQL visibility semantics (SAVEPOINT, not a second commit).
"""

import threading
from unittest.mock import patch

import pytest
from sqlalchemy import text as sa_text
from sqlalchemy.exc import OperationalError

from extensions import db
from models import Currency
from utils.db_safety import (
    NestedTransactionError,
    _txn_depth,
    atomic_transaction,
    release_session,
    retry_transaction,
    safe_commit,
)

# Three-character codes are free of collisions with the seeded ILS/AED/USD rows.
_PROBE_CODES = ("W1A", "W1B", "W1C")


@pytest.fixture
def currency_probe():
    """Clean committed probe rows before and after each real-DB test."""

    def _clean():
        db.session.rollback()
        for code in _PROBE_CODES:
            db.session.query(Currency).filter(Currency.code == code).delete(synchronize_session=False)
        db.session.commit()

    _clean()
    yield
    _clean()


def _committed_codes() -> set[str]:
    """Read probe rows on a *separate* connection: only committed data is visible."""
    with db.engine.connect() as connection:
        rows = connection.execute(sa_text("SELECT code FROM currencies WHERE code IN ('W1A', 'W1B', 'W1C')")).fetchall()
    return {row[0] for row in rows}


class TestAtomicTransactionDepthZero:
    def test_commits_on_success(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("sale_creation"):
                pass
            mock_db.session.commit.assert_called_once()
            mock_db.session.rollback.assert_not_called()
            mock_db.session.begin_nested.assert_not_called()

    def test_rolls_back_and_reraises_on_error(self):
        with patch("utils.db_safety.db") as mock_db:
            with pytest.raises(RuntimeError, match="boom"), atomic_transaction("fail_op"):
                raise RuntimeError("boom")
            mock_db.session.rollback.assert_called_once()
            mock_db.session.commit.assert_not_called()
            mock_db.session.begin_nested.assert_not_called()

    def test_outermost_commits_once_when_nested_call_succeeds(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("outer"):
                with atomic_transaction("inner"):
                    pass
            mock_db.session.commit.assert_called_once()
            mock_db.session.rollback.assert_not_called()
            mock_db.session.begin_nested.assert_called_once()
            savepoint = mock_db.session.begin_nested.return_value
            savepoint.commit.assert_called_once()
            savepoint.rollback.assert_not_called()


class TestNestedAtomicTransaction:
    def test_nested_exit_does_not_commit_outer_work(self, currency_probe):
        # The caller's write is pending before the outermost boundary opens.
        db.session.add(Currency(code="W1A", name="Outer work"))
        with atomic_transaction("outer"):
            db.session.flush()
            assert "W1A" not in _committed_codes()
            with atomic_transaction("inner"):
                pass
            # A nested boundary released a savepoint; it did not commit.
            assert "W1A" not in _committed_codes()
        assert "W1A" in _committed_codes()

    def test_inner_exception_rolls_back_only_inner_step_and_outer_survives(self, currency_probe):
        db.session.add(Currency(code="W1A", name="Outer work"))
        with atomic_transaction("outer"):
            db.session.flush()
            with pytest.raises(ValueError, match="inner boom"):
                with atomic_transaction("inner"):
                    db.session.add(Currency(code="W1B", name="Inner work"))
                    db.session.flush()
                    raise ValueError("inner boom")
            # The caller catches the failure; its own work is still intact.
            assert db.session.query(Currency).filter_by(code="W1A").one() is not None
            assert db.session.query(Currency).filter_by(code="W1B").first() is None
        assert "W1A" in _committed_codes()
        assert "W1B" not in _committed_codes()

    def test_uncaught_inner_exception_rolls_back_outer(self, currency_probe):
        with pytest.raises(ValueError, match="inner boom"):
            with atomic_transaction("outer"):
                db.session.add(Currency(code="W1A", name="Outer work"))
                db.session.flush()
                with atomic_transaction("inner"):
                    db.session.add(Currency(code="W1B", name="Inner work"))
                    db.session.flush()
                    raise ValueError("inner boom")
        assert "W1A" not in _committed_codes()
        assert "W1B" not in _committed_codes()

    def test_inner_failure_uses_savepoint_rollback_only(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("outer"):
                with pytest.raises(ValueError, match="inner boom"):
                    with atomic_transaction("inner"):
                        raise ValueError("inner boom")
            mock_db.session.commit.assert_called_once()
            mock_db.session.rollback.assert_not_called()
            savepoint = mock_db.session.begin_nested.return_value
            savepoint.rollback.assert_called_once()
            savepoint.commit.assert_not_called()

    def test_depth_is_reset_after_success_and_after_caught_failure(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("first"):
                with atomic_transaction("nested-ok"):
                    pass
            assert _txn_depth.get() == 0

            with atomic_transaction("second"):
                with pytest.raises(ValueError):
                    with atomic_transaction("nested-bad"):
                        raise ValueError("caught")
            assert _txn_depth.get() == 0

            # A leaked depth would have turned this independent call into a
            # savepoint and silently stopped committing it.
            assert safe_commit("after nesting") is True
            assert mock_db.session.commit.call_count == 3
            assert mock_db.session.begin_nested.call_count == 2


class TestDeepNesting:
    def test_three_levels_release_two_savepoints_and_commit_once(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("outer"):
                assert _txn_depth.get() == 1
                with atomic_transaction("middle"):
                    assert _txn_depth.get() == 2
                    with atomic_transaction("inner"):
                        assert _txn_depth.get() == 3
                    assert _txn_depth.get() == 2
                assert _txn_depth.get() == 1
            assert _txn_depth.get() == 0

            mock_db.session.commit.assert_called_once()
            mock_db.session.rollback.assert_not_called()
            assert mock_db.session.begin_nested.call_count == 2
            # Same savepoint mock is returned twice; both must be released.
            assert mock_db.session.begin_nested.return_value.commit.call_count == 2

    def test_caught_deep_failure_resets_depth_and_outer_still_commits(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("outer"):
                with atomic_transaction("middle"):
                    with pytest.raises(ValueError, match="deep boom"):
                        with atomic_transaction("inner"):
                            raise ValueError("deep boom")
                    assert _txn_depth.get() == 2
                assert _txn_depth.get() == 1
            assert _txn_depth.get() == 0

            mock_db.session.commit.assert_called_once()
            mock_db.session.rollback.assert_not_called()
            assert mock_db.session.begin_nested.call_count == 2
            assert mock_db.session.begin_nested.return_value.rollback.call_count == 1

    def test_depth_is_per_context_not_process_wide(self):
        with patch("utils.db_safety.db") as mock_db:
            observed: dict[str, int] = {}

            def worker(name: str):
                with atomic_transaction(f"outer-{name}"):
                    observed[name] = _txn_depth.get()
                    with atomic_transaction(f"inner-{name}"):
                        pass

            threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                assert not thread.is_alive()

            assert observed == {"a": 1, "b": 1}
            assert mock_db.session.commit.call_count == 2
            assert mock_db.session.begin_nested.call_count == 2


class TestSessionEndingHelpers:
    def test_safe_commit_rejected_inside_nested_boundary(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("outer"):
                with atomic_transaction("inner"):
                    with pytest.raises(NestedTransactionError, match="safe_commit"):
                        safe_commit("must not commit the outer work")
            mock_db.session.commit.assert_called_once()
            mock_db.session.rollback.assert_not_called()

    def test_release_session_rejected_inside_nested_boundary(self):
        with patch("utils.db_safety.db") as mock_db:
            with atomic_transaction("outer"):
                with atomic_transaction("inner"):
                    with pytest.raises(NestedTransactionError, match="release_session"):
                        release_session("must not discard the outer work")
            mock_db.session.commit.assert_called_once()
            mock_db.session.rollback.assert_not_called()

    def test_safe_commit_outside_boundary_keeps_legacy_behaviour(self):
        with patch("utils.db_safety.db") as mock_db:
            assert safe_commit("ok") is True
            mock_db.session.commit.assert_called_once()

    def test_safe_commit_returns_false_on_failure(self):
        with patch("utils.db_safety.db") as mock_db:
            mock_db.session.commit.side_effect = Exception("db down")
            assert safe_commit("bad") is False
            mock_db.session.rollback.assert_called_once()

    def test_release_session_noop_when_no_transaction(self):
        with patch("utils.db_safety.db") as mock_db:
            mock_db.session.return_value.in_transaction.return_value = False
            assert release_session("idle") is False
            mock_db.session.return_value.rollback.assert_not_called()

    def test_release_session_rolls_back_when_transaction_active(self):
        with patch("utils.db_safety.db") as mock_db:
            mock_db.session.return_value.in_transaction.return_value = True
            assert release_session("dirty") is True
            mock_db.session.return_value.rollback.assert_called_once()


def _db_error(code=None, message="database error"):
    """An OperationalError shaped like psycopg2's (SQLSTATE on .orig)."""
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    return OperationalError(message, None, SimpleNamespace(pgcode=code))


class TestTransientTransactionError:
    def test_deadlock_is_transient(self):
        from utils.db_safety import _is_transient_transaction_error

        assert _is_transient_transaction_error(_db_error("40P01", "deadlock detected")) is True

    def test_serialization_failure_is_transient(self):
        from utils.db_safety import _is_transient_transaction_error

        assert _is_transient_transaction_error(_db_error("40001")) is True

    def test_lock_not_available_is_not_transient(self):
        from utils.db_safety import _is_transient_transaction_error

        assert _is_transient_transaction_error(_db_error("55P03", "could not obtain lock")) is False

    def test_message_fallback_detects_deadlock_without_sqlstate(self):
        from utils.db_safety import _is_transient_transaction_error

        assert _is_transient_transaction_error(RuntimeError("deadlock detected")) is True
        assert _is_transient_transaction_error(RuntimeError("boom")) is False


@pytest.fixture
def retry_db():
    """Session double used by the retry-transaction tests."""
    with patch("utils.db_safety.db") as mock_db:
        mock_db.session.return_value.in_transaction.return_value = True
        yield mock_db


class TestRetryTransaction:
    def test_retries_deadlock_then_returns_result(self, retry_db):
        attempts = []

        @retry_transaction("unit_work")
        def work():
            attempts.append(1)
            if len(attempts) == 1:
                raise _db_error("40P01", "deadlock detected")
            return "done"

        with patch("utils.db_safety.time.sleep") as sleep:
            assert work() == "done"
        assert len(attempts) == 2
        savepoint = retry_db.session.begin_nested.return_value
        assert savepoint.rollback.call_count == 1
        assert savepoint.commit.call_count == 1
        sleep.assert_called_once()

    def test_retries_serialization_failure(self, retry_db):
        attempts = []

        @retry_transaction("unit_work")
        def work():
            attempts.append(1)
            if len(attempts) == 1:
                raise _db_error("40001", "could not serialize access")
            return "ok"

        with patch("utils.db_safety.time.sleep"):
            assert work() == "ok"
        assert len(attempts) == 2

    def test_non_transient_error_is_not_retried(self, retry_db):
        attempts = []

        @retry_transaction("unit_work")
        def work():
            attempts.append(1)
            raise ValueError("business refusal")

        with pytest.raises(ValueError, match="business refusal"):
            work()
        assert len(attempts) == 1
        retry_db.session.begin_nested.return_value.rollback.assert_called_once()
        retry_db.session.begin_nested.return_value.commit.assert_not_called()

    def test_exhausted_attempts_reraises_last_error(self, retry_db):
        attempts = []

        @retry_transaction("unit_work", max_attempts=3)
        def work():
            attempts.append(1)
            raise _db_error("40P01", "deadlock detected")

        with patch("utils.db_safety.time.sleep"), pytest.raises(OperationalError):
            work()
        assert len(attempts) == 3

    def test_no_active_transaction_runs_once_without_savepoint(self, retry_db):
        retry_db.session.return_value.in_transaction.return_value = False
        attempts = []

        @retry_transaction("unit_work")
        def work():
            attempts.append(1)
            raise _db_error("40P01", "deadlock detected")

        with pytest.raises(OperationalError):
            work()
        assert len(attempts) == 1
        retry_db.session.begin_nested.assert_not_called()

    def test_success_first_attempt_releases_savepoint(self, retry_db):
        @retry_transaction("unit_work")
        def work():
            return 42

        assert work() == 42
        retry_db.session.begin_nested.return_value.commit.assert_called_once()
        retry_db.session.begin_nested.return_value.rollback.assert_not_called()
