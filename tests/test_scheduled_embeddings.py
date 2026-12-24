"""Offline checks for login catch-up, daily rollover and systemd exit handling."""
from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from src import scheduled_embeddings as task


@pytest.mark.parametrize("month", [1, 7])
@pytest.mark.parametrize("hour,minute,expected", [
    (3, 0, True), (11, 14, False), (11, 15, True), (16, 0, True),
])
def test_login_only_recovers_a_slot_in_its_quota_day(month, hour, minute, expected):
    instant = datetime(2026, month, 10, hour, minute, tzinfo=ZoneInfo("Africa/Cairo"))
    assert task.due(instant.timestamp()) is expected


def test_early_login_does_not_submit(monkeypatch):
    monkeypatch.setattr(task, "due", lambda now: False)
    monkeypatch.setattr(task.daily, "execute", Mock(side_effect=AssertionError))
    assert task.main() == 0


@pytest.mark.parametrize("status,retry,code", [
    ("offline", True, 75), ("busy", False, 75), ("rate_limited", True, 75),
    ("embedding_error", True, 75), ("embedding_error", False, 1),
    ("invalid_ledger", True, 1), ("key_changed", False, 1),
    ("daily_quota", False, 0), ("local_limit", False, 0), ("day_boundary", False, 0),
    ("complete", False, 0),
])
def test_only_verified_completion_disables_timer(monkeypatch, status, retry, code):
    monkeypatch.setattr(task, "due", lambda now: True)
    run = Mock(return_value={"status": status, "retryable": retry})
    disable = Mock()
    monkeypatch.setattr(task.daily, "execute", run)
    monkeypatch.setattr(task.subprocess, "run", disable)
    assert task.main() == code
    run.assert_called_once_with("run")
    if status == "complete":
        disable.assert_called_once_with(["systemctl", "--user", "disable", "--now",
                                         "musnad-embeddings.timer"], check=True)
    else:
        disable.assert_not_called()
