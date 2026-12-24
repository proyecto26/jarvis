"""DANTE_REQUIRE_INTEGRATION=1 turns skipped integration coverage into failures."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration import importorskip

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("value,expected", [(None, pytest.skip.Exception),
                                            ("1", ModuleNotFoundError)])
def test_missing_module(monkeypatch, value, expected):
    monkeypatch.delenv("DANTE_REQUIRE_INTEGRATION", raising=False)
    if value:
        monkeypatch.setenv("DANTE_REQUIRE_INTEGRATION", value)
    with pytest.raises(expected):
        importorskip("dante_no_such_module")


@pytest.mark.parametrize("value,code", [(None, 0), ("1", 1)])
def test_selftest_without_fastapi(value, code):
    env = {k: v for k, v in os.environ.items() if k != "DANTE_REQUIRE_INTEGRATION"}
    if value:
        env["DANTE_REQUIRE_INTEGRATION"] = value
    script = ("import sys; sys.modules['fastapi'] = None\n"
              "from triforce.server.selftest import main\n"
              "sys.exit(main())")
    proc = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                          capture_output=True, text=True)
    assert proc.returncode == code, proc.stdout + proc.stderr
