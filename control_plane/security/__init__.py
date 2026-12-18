"""Access primitives: service token, per-call tokens, WebSocket tickets, client IP.

A leaf package (ARCHITECTURE §1.3): it holds no FastAPI dependencies and
imports nothing from ``api`` or ``services``. ``control_plane/api/deps.py``
turns these into request dependencies.
"""
