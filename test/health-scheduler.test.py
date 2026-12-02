#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later

"""Focused safety tests for the read-only scheduler collector."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "health-scheduler.py"
SPEC = importlib.util.spec_from_file_location("health_scheduler", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def main() -> None:
    overflow = MODULE.run_bounded(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * (8 * 1024 * 1024 + 1))"],
        5,
    )
    assert overflow.returncode == 75
    assert overflow.stdout == ""
    assert overflow.timed_out is False

    aggregate_overflow = MODULE.run_bounded(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('x' * (5 * 1024 * 1024)); sys.stderr.write('y' * (5 * 1024 * 1024))",
        ],
        5,
    )
    assert aggregate_overflow.returncode == 75
    assert aggregate_overflow.stdout == ""
    assert aggregate_overflow.stderr == "output exceeded collector limit"

    timed_out = MODULE.run_bounded([sys.executable, "-c", "import time; time.sleep(5)"], 0.05)
    assert timed_out.returncode == 124
    assert timed_out.timed_out is True

    missing_next, missing_errors = MODULE._timer_schedule({
        "OnUnitActiveSec": "30s",
        "AccuracySec": "1s",
    })
    assert missing_next["next_trigger"] is None
    assert "missing-next-trigger" in missing_errors

    # Keep the subprocess path explicit so descriptor cleanup is exercised even
    # when the child exits nonzero.
    failed = MODULE.run_bounded([sys.executable, "-c", "raise SystemExit(3)"], 5)
    assert failed.returncode == 3

    # An active timer that is elapsed rather than waiting cannot prove that a
    # future health check is scheduled.
    container_id = "a" * 64
    ref = MODULE.ContainerRef(uid=0, container_id=container_id, name="fixture", source_index=0)
    next_trigger = "Mon 2026-09-08 12:01:30 EDT"

    def fake_systemctl(argv, _timeout):
        if "list-units" in argv:
            return MODULE.CommandResult(
                list(argv), 0, "podman-healthcheck@fixture.timer loaded active waiting -\n", ""
            )
        if "podman-healthcheck@fixture.timer" in argv:
            return MODULE.CommandResult(
                list(argv),
                0,
                "Id=podman-healthcheck@fixture.timer\n"
                "ActiveState=active\nSubState=elapsed\n"
                "Unit=podman-healthcheck@fixture.service\n"
                "OnUnitActiveSec=30s\nAccuracySec=1s\n"
                f"NextElapseUSecRealtime={next_trigger}\n\n",
                "",
            )
        return MODULE.CommandResult(
            list(argv),
            0,
            "Id=podman-healthcheck@fixture.service\n"
            "ActiveState=active\nSubState=running\n"
            "ExecStart=/usr/bin/podman healthcheck run fixture\n\n",
            "",
        )

    with patch.object(MODULE, "run_bounded", fake_systemctl):
        coverage = MODULE.collect_coverage([ref], uid=0, manager="system", systemctl_bin="fixture-systemctl")
    record = coverage["containers"][ref.key]
    assert record["active_coverage_count"] == 0
    assert any(item["reason"] == "timer-not-waiting" for item in coverage["unattributed_health_timers"])

    # Real one-shot health execution: timer running, service activating/start,
    # recurring cadence retained, and no next elapse until completion.
    for service_state in [
        "ActiveState=activating\nSubState=start",
        "ActiveState=active\nSubState=running",
    ]:

        def executing_systemctl(argv, timeout, service_state=service_state):
            result = fake_systemctl(argv, timeout)
            if "podman-healthcheck@fixture.timer" in argv:
                result.stdout = result.stdout.replace("SubState=elapsed", "SubState=running").replace(
                    f"NextElapseUSecRealtime={next_trigger}\n", ""
                )
            elif "list-units" not in argv:
                result.stdout = result.stdout.replace("ActiveState=active\nSubState=running", service_state)
            return result

        with patch.object(MODULE, "run_bounded", executing_systemctl):
            result = MODULE.collect_coverage([ref], uid=0, manager="system", systemctl_bin="fixture-systemctl")
        assert result["containers"][ref.key]["coverage_status"] == "covered", service_state
    _, errors = MODULE._timer_schedule({"AccuracySec": "1s"}, executing=True)
    assert "missing-recurring-interval" in errors and "missing-next-trigger" in errors

    # A one-shot can complete between the timer and service snapshots. Only a
    # fresh waiting timer with its next trigger resolves that inconsistent pair.
    for refreshed_state, expected in [
        ("waiting", "covered"),
        ("elapsed", "uncovered"),
        ("running", "uncovered"),
        ("missing", "uncovered"),
        ("timeout", "uncovered"),
    ]:
        timer_reads = 0

        def raced_systemctl(argv, timeout, refreshed_state=refreshed_state):
            nonlocal timer_reads
            result = fake_systemctl(argv, timeout)
            if "list-units" in argv:
                return result
            if "podman-healthcheck@fixture.timer" in argv:
                timer_reads += 1
                if timer_reads == 1:
                    result.stdout = result.stdout.replace("SubState=elapsed", "SubState=running")
                elif refreshed_state == "timeout":
                    return MODULE.CommandResult(list(argv), 124, "", "", timed_out=True)
                elif refreshed_state == "missing":
                    result.stdout = ""
                else:
                    result.stdout = result.stdout.replace("SubState=elapsed", "SubState=" + refreshed_state)
            else:
                result.stdout = result.stdout.replace(
                    "ActiveState=active\nSubState=running", "ActiveState=inactive\nSubState=dead"
                )
            return result

        with patch.object(MODULE, "run_bounded", raced_systemctl):
            result = MODULE.collect_coverage([ref], uid=0, manager="system", systemctl_bin="fixture-systemctl")
        assert timer_reads == 2  # One reconciliation only, no retry loop.
        record = result["containers"][ref.key]
        assert record["coverage_status"] == expected, refreshed_state
        if refreshed_state == "waiting":
            assert record["effective_interval_seconds"] == 30
            assert record["schedules"][0]["next_trigger"] == next_trigger

    print("health-scheduler safety tests: PASS")


if __name__ == "__main__":
    main()
