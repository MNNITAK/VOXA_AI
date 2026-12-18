"""Connector tool bridge (ARCHITECTURE §7.2). Owned by F4a.

Exposes the workspace's connector tools to the live call as ``kind="bridge"``
tools that POST to ``/internal/v1/calls/{id}/tools/{name}``; the control
plane's executor enforces policy. The worker never holds connector
credentials. Empty in W0-1: no bridge tool is registered.
"""
