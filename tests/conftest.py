"""Shared pytest fixtures."""

import os

from tests.safe_database import isolate

isolate(os.environ)  # before anything imports the gateway

from tests.coaching_harness import env, env_without_capella  # noqa: E402, F401
