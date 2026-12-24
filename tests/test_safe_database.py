"""A test run must not be able to reach the live gateway's database."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
LIVE = "postgresql+psycopg://gw:hunter2@127.0.0.1:5432/workspace_mcp"


def test_a_database_that_is_not_named_for_tests_is_refused_without_its_password():
    from tests.safe_database import UNREACHABLE, throwaway_url

    with pytest.raises(RuntimeError) as e:
        throwaway_url({"TEST_DATABASE_URL": LIVE})
    assert "workspace_mcp" in str(e.value) and "hunter2" not in str(e.value)
    assert throwaway_url({"TEST_DATABASE_URL": LIVE + "_test"}) == LIVE + "_test"
    assert throwaway_url({"DATABASE_URL": LIVE}) == UNREACHABLE


def test_the_live_env_file_and_environment_are_ignored(tmp_path):
    (tmp_path / ".env").write_text(f"DATABASE_URL={LIVE}\nCAPELLA_USERNAME=live\n")
    code = (
        "import tests.conftest\n"
        "from gateway.config import Settings, get_settings\n"
        "s = get_settings()\n"
        "print(s.database_url.rsplit('/', 1)[1], s.capella_username, s.capella_password)\n"
    )
    environ = {k: v for k, v in os.environ.items() if k != "TEST_DATABASE_URL"}
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={
            **environ,
            "DATABASE_URL": LIVE,
            "CAPELLA_PASSWORD": "live",
            "PYTHONPATH": f"{ROOT}:{ROOT}/src",
        },
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.split() == ["unreachable_test?connect_timeout=1", "None", "None"]
