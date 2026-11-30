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

from extensions import db
from models import Currency
from utils.db_safety import (
    NestedTransactionError,
    _txn_depth,
    atomic_transaction,
    release_session,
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
