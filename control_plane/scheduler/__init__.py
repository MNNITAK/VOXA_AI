"""Dialling, crash recovery and the loops that drive them (ARCHITECTURE §5).

TEMPORARY(F2): runs inside the control plane process, and dials calls that
``services.calls.launch`` queued. F2 gives it its own process and lets it claim
briefs; :class:`~control_plane.scheduler.journal.DatabaseJournal`, the reconciler
and the job runner stay as they are.
"""
