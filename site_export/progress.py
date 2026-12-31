"""Estimate the time left for the known crawl queue."""

import json
from collections import deque
from datetime import datetime, timezone
from math import ceil
from statistics import median


def iso_utc(timestamp):
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


class CrawlProgress:
    def __init__(self, samples=(), last_estimate=None):
        self.samples = deque(samples, maxlen=12)
        self.last_estimate = last_estimate

    def snapshot(self, *, phase, saved, pending, discovery_pending, holds, now, stop_reason=None):
        work_remaining = bool(pending or discovery_pending)
        page_time = median(self.samples) if self.samples else None
        retry_at = min((until for until in holds if until is not None), default=None)
        estimate = None

        if phase == "publishing":
            state = "publishing"
        elif phase == "finished" and not work_remaining:
            state = "queue_drained"
        elif work_remaining and None in holds:
            state = "access_blocked"
        elif work_remaining and holds:
            state = "waiting_for_retry"
        elif phase == "finished":
            state = "awaiting_resume"
        elif pending and len(self.samples) >= 2:
            state = "estimated"
            seconds = ceil(page_time * pending)
            estimate = {"remaining_seconds": seconds, "estimated_finish_at": iso_utc(now + seconds),
                        "estimated_at": iso_utc(now), "queued_pages": pending}
            self.last_estimate = estimate
        else:
            state = "measuring"

        return {
            "phase": phase,
            "state": state,
            "updated_at": iso_utc(now),
            "pages_saved": saved,
            "queued_pages": pending,
            "sitemap_pending": discovery_pending,
            "sample_count": len(self.samples),
            "median_seconds_per_page": round(page_time, 3) if page_time is not None else None,
            "remaining_seconds": 0 if state == "queue_drained" else (estimate and estimate["remaining_seconds"]),
            "estimated_finish_at": estimate["estimated_finish_at"] if estimate else None,
            "retry_at": iso_utc(retry_at) if work_remaining and retry_at is not None else None,
            "stop_reason": stop_reason,
            "last_estimate": self.last_estimate,
        }


def write_progress(path, progress):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(progress, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def progress_message(progress):
    saved, queued = progress["pages_saved"], progress["queued_pages"]
    prefix = f"Progress: {saved} pages saved, {queued} queued."
    state = progress["state"]
    if state == "estimated":
        minutes, seconds = divmod(progress["remaining_seconds"], 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            duration = f"{hours}h {minutes:02}m"
        elif minutes:
            duration = f"{minutes}m {seconds:02}s"
        else:
            duration = f"{seconds}s"
        detail = f" ETA ~{duration} for the current queue."
    elif state == "measuring":
        detail = " ETA pending crawl measurements."
    elif state == "waiting_for_retry":
        detail = " ETA pending cooldown and resume."
        if progress["retry_at"]:
            detail = f" Earliest retry at {progress['retry_at']}. ETA pending resume."
    elif state == "access_blocked":
        detail = " ETA unavailable while an origin is blocked."
    elif state == "publishing":
        detail = " Writing the replay archive and agent bundle."
    elif state == "awaiting_resume":
        detail = f" Capture stopped ({progress['stop_reason']}). Resume to continue."
    else:
        detail = " Crawl queue drained. Bundle saved."
    return prefix + detail
