"""24/7 Seller-Financing Acquisition Autopilot runner (invoked every 15 minutes)."""

from __future__ import annotations

from datetime import datetime
import os
from typing import Any

from acquisitions import notifier, pursuer, scanner, store as acq_store
from core.logbook import get_logger

log = get_logger(__name__)


def _scan_needed(conn) -> bool:
    interval_h = max(1, int(os.environ.get("ACQ_SCAN_INTERVAL_HOURS", "6") or "6"))
    last = acq_store.last_scan_time(conn)
    if not last:
        return True
    try:
        age_h = (datetime.now() - datetime.fromisoformat(last)).total_seconds() / 3600.0
    except ValueError:
        return True
    if age_h >= interval_h:
        return True
    stats = acq_store.summary_stats(conn)
    if stats["queued"] == 0 and age_h >= 1.5:
        return True
    return False


def run_tick(conn=None, *, force_scan: bool = False) -> dict[str, Any]:
    """Run one complete 24/7 Acquisition Autopilot cycle:
      1. Check IMAP inbox for YES/NO broker replies & send instant owner alerts.
      2. Scan business brokerages & real estate platforms when due.
      3. Pursue queued/due seller-financing opportunities via paced SMTP.
    """
    enabled = os.environ.get("ACQ_AUTOPILOT_ENABLED", "0").strip() == "1"
    if not enabled and not force_scan:
        return {"ok": True, "ran": False, "reason": "paused"}

    owns_conn = conn is None
    if conn is None:
        conn = acq_store.connect()
    try:
        replies = notifier.check_replies_and_alert(conn)
        scan_res = {"found": 0, "new": 0}
        if force_scan or _scan_needed(conn):
            scan_res = scanner.run_brokerage_scan(conn)
        pursue_res = pursuer.pursue_due_deals(conn)
        return {
            "ok": True,
            "ran": True,
            "replies": replies,
            "scan": scan_res,
            "pursue": pursue_res,
        }
    finally:
        if owns_conn:
            conn.close()


def main() -> int:
    res = run_tick()
    log.info("Acquisition Autopilot tick: %s", res)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
