"""Entry point for the Musnad systemd user timer, independent of Codex."""
from datetime import datetime, timedelta
import json
import os
import subprocess
import time
from zoneinfo import ZoneInfo

from src import daily_embeddings as daily

TIMER = "musnad-embeddings.timer"


def due(now):
    """A login may recover the latest 11:15 slot only within its Pacific quota day."""
    local = datetime.fromtimestamp(now, ZoneInfo("Africa/Cairo"))
    slot = local.replace(hour=11, minute=15, second=0, microsecond=0)
    if local < slot:
        slot -= timedelta(days=1)
    return daily.day(slot.timestamp()) == daily.day(now)


def main():
    if not due(time.time()):
        print("Waiting for the next Cairo slot")
        return 0
    result = daily.execute("run")
    print(json.dumps(result), flush=True)
    status = result["status"]
    if status == "complete":
        # The index has passed the final read-back. Stop only this user timer.
        subprocess.run(["systemctl", "--user", "disable", "--now", TIMER], check=True)
        return 0
    if status in {"local_limit", "daily_quota", "day_boundary"}:
        return 0
    if status == "busy" or (result.get("retryable") and status in {
            "offline", "rate_limited", "embedding_error"}):
        return os.EX_TEMPFAIL
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
