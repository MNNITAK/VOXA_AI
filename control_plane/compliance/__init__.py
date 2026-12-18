"""Compliance: the dial/transfer gate, permits, audit (ARCHITECTURE §6).

Import the submodules directly: ``services.telephony`` may depend on
:mod:`control_plane.compliance.permit` only (§1.3), so this package
``__init__`` deliberately imports nothing.
"""
