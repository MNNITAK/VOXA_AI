"""Isolate the suite from the developer's ``.env``.

``Settings`` reads ``REPO_ROOT/.env`` for any field a caller does not pass, so
without this every test that constructs ``Settings`` inherits whatever the
machine happens to be configured for. That is a real defect and not a
theoretical one: configuring Clerk locally (``AUTH_PROVIDER=clerk``,
``AUTO_PROVISION_WORKSPACE=true``) silently turned four passing assertions red,
including two that guard tenant isolation — the tests were only green because
the file happened not to set those keys yet.

Tests must describe the code's behaviour, not the machine's configuration, so
the file is switched off for the whole session. Everything the suite genuinely
needs (``DATABASE_URL``, ``MASTER_KEY``) is already set explicitly by the test
modules themselves, which is why disabling the file loses nothing.

Deliberately not solved by adding the missing keys to each test's defaults:
that fixes today's four failures and leaves the next ``.env`` key free to break
a different test, at a moment when nobody is looking at this file.
"""

from __future__ import annotations

from core.config.settings import Settings

# Mutated rather than subclassed because production code calls `Settings()`
# directly through `get_settings()`; a subclass would not be picked up.
Settings.model_config["env_file"] = None
