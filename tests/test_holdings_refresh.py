"""The scheduled script can rebuild the holdings export before analysing it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_scheduled_analysis.sh"


def run(tmp_path, command):
    holdings = tmp_path / "holdings.json"
    python = tmp_path / "python"
    python.write_text(f'#!/usr/bin/env bash\ncat "{holdings}" >> "{tmp_path}/seen"\n')
    python.chmod(0o755)
    env = {
        **os.environ,
        "TRADILITY_HOLDINGS_FILE": str(holdings),
        "TRADILITY_OUTPUT_FILE": str(tmp_path / "out.json"),
        "TRADILITY_PYTHON": str(python),
        "TRADILITY_FETCH_ORDERS": "0",
        "TRADILITY_FETCH_INCOME": "0",
        "TRADILITY_HOLDINGS_REFRESH_COMMAND": command,
    }
    done = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )
    return done, (tmp_path / "seen").read_text()


def test_the_export_is_rebuilt_before_the_analysis_reads_it(tmp_path):
    builder = tmp_path / "build"
    builder.write_text(f'#!/usr/bin/env bash\necho "$1" > "{tmp_path}/holdings.json"\n')
    builder.chmod(0o755)
    done, seen = run(tmp_path, f"{builder} fresh")
    assert done.returncode == 0, done.stderr
    assert seen == "fresh\n"


def test_a_failed_rebuild_keeps_the_previous_export(tmp_path):
    (tmp_path / "holdings.json").write_text("previous\n")
    done, seen = run(tmp_path, "false")
    assert done.returncode == 0 and seen == "previous\n"
    assert "holdings refresh failed" in done.stderr
