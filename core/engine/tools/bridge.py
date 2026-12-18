"""Connector tool bridge (ARCHITECTURE §7.2). Owned by F4a; empty in W0-1.

Connector tools reach the live call as ``ToolConfig(kind="connector")``, compiled
per workspace into the plan. F4a implements here the
:data:`~core.engine.tools.context.ConnectorDispatcher` that the worker installs
with ``ToolRegistry.set_connector_dispatcher()``. The tool to run is
``config.connector_target`` (the dotted catalog name, never the LLM-safe one). It calls
``POST /internal/v1/tools/execute`` with the service token and ``X-Call-Token``;
the control plane's executor enforces policy and loads the accounts, so the
worker never holds connector credentials.
"""
