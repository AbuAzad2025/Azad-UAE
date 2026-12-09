"""Unit tests for the in-process backup scheduler decisions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services.backup_scheduler import is_backup_due, latest_slot

NOW = datetime(2026, 12, 10, 10, 30, tzinfo=UTC)


def _settings(**over):
    base = {"enabled": True, "frequency": "daily", "backup_time": "02:00", "keep_count": 10}
    base.update(over)
    return base


class TestLatestSlot:
    def test_daily_slot_is_today_when_passed(self):
        assert latest_slot(_settings(), NOW) == datetime(2026, 12, 10, 2, 0, tzinfo=UTC)

    def test_daily_slot_is_yesterday_before_the_time(self):
        early = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
        assert latest_slot(_settings(), early) == datetime(2026, 12, 9, 2, 0, tzinfo=UTC)

    def test_hourly_slot_is_the_current_hour(self):
        assert latest_slot(_settings(frequency="hourly"), NOW) == datetime(2026, 12, 10, 10, 0, tzinfo=UTC)

    def test_weekly_slot_is_the_most_recent_monday(self):
        assert latest_slot(_settings(frequency="weekly"), NOW) == datetime(2026, 12, 7, 2, 0, tzinfo=UTC)

    def test_monthly_slot_is_the_first_of_the_month(self):
        assert latest_slot(_settings(frequency="monthly"), NOW) == datetime(2026, 12, 1, 2, 0, tzinfo=UTC)

    def test_monthly_before_the_time_falls_back_to_last_month(self):
        now = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
        assert latest_slot(_settings(frequency="monthly"), now) == datetime(2026, 11, 1, 2, 0, tzinfo=UTC)

    @pytest.mark.parametrize("bad", ["", "bogus", "25:99", "1"])
    def test_an_invalid_time_falls_back_to_02_00(self, bad):
        assert latest_slot(_settings(backup_time=bad), NOW) == datetime(2026, 12, 10, 2, 0, tzinfo=UTC)


class TestIsBackupDue:
    def test_never_run_is_due(self):
        assert is_backup_due(_settings(), {}, NOW) is True

    def test_disabled_is_never_due(self):
        assert is_backup_due(_settings(enabled=False), {}, NOW) is False

    def test_run_after_the_slot_is_not_due(self):
        state = {"last_run_at": (NOW - timedelta(minutes=5)).isoformat()}
        assert is_backup_due(_settings(), state, NOW) is False

    def test_run_before_the_slot_is_due_again(self):
        state = {"last_run_at": (NOW - timedelta(days=1)).isoformat()}
        assert is_backup_due(_settings(), state, NOW) is True

    def test_catch_up_after_downtime(self):
        # The machine was off at 02:00; the first check afterwards still runs.
        state = {"last_run_at": datetime(2026, 12, 9, 2, 5, tzinfo=UTC).isoformat()}
        assert is_backup_due(_settings(), state, NOW) is True

    def test_unparsable_state_is_treated_as_never_run(self):
        assert is_backup_due(_settings(), {"last_run_at": "not-a-date"}, NOW) is True
