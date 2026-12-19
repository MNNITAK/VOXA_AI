"""Telling the owner of a workspace what happened (ARCHITECTURE §8 "Notifications").

``notices`` says which events are worth a message and words it, ``channels``
sends to Telegram and email, ``jobs`` connects both to the event dispatcher.
The dashboard gets its copy from ``services.live_events``.
"""

from control_plane.notify.jobs import NOTIFY_JOB, jobs_for, run_notify_job
from control_plane.notify.notices import Notice, NotifyPrefs, notice_for

__all__ = ["NOTIFY_JOB", "Notice", "NotifyPrefs", "jobs_for", "notice_for", "run_notify_job"]
