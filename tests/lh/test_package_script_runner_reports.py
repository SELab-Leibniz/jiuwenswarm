"""A package script or wrapper that starts Jest or Vitest is judged by their own summaries."""

from __future__ import annotations

import pytest

from jiuwenswarm.lh import verification_diagnosis as diagnosis

JEST_PASS = "PASS checks/a.test.js\n\nTest Suites: 1 passed, 1 total\nTests:       9 passed, 9 total\nTime: 1 s\n"
JEST_FAIL = "FAIL checks/a.test.js\n  ● a > b\n\n    expect(received).toBe(expected)\n\nTests:       1 failed, 8 passed, 9 total\n"
VITEST_PASS = " RUN  v1.6.0 /repo\n\n Test Files  1 passed (1)\n      Tests  9 passed (9)\n   Duration  1s\n"
VITEST_FAIL = " Test Files  1 failed (1)\n      Tests  1 failed | 8 passed (9)\n"


def _row(output: str, code: int, *, stderr: bool = False) -> dict[str, object]:
    return {
        "status": "passed" if code == 0 else "failed",
        "exit_code": code,
        "stdout_tail": "" if stderr else output,
        "stderr_tail": output if stderr else "",
    }


@pytest.mark.parametrize("command", ["pnpm test -- checks/a.test.js", "npm test", "./node_modules/.bin/jest checks"])
@pytest.mark.parametrize("stderr", [False, True])
def test_jest_summary_decides_a_package_script(command: str, stderr: bool) -> None:
    assert diagnosis.result_for(_row(JEST_PASS, 0, stderr=stderr), command) == "passed"
    assert diagnosis.result_for(_row(JEST_FAIL, 1, stderr=stderr), command) == "failed"


@pytest.mark.parametrize("command", ["npx vitest run checks/a.test.js", "pnpm test", "bash -c './node_modules/.bin/vitest run'"])
def test_vitest_summary_is_read(command: str) -> None:
    assert diagnosis.result_for(_row(VITEST_PASS, 0), command) == "passed"
    assert diagnosis.result_for(_row(VITEST_FAIL, 1), command) == "failed"


def test_package_script_without_a_report_stays_unknown() -> None:
    assert diagnosis.result_for(_row("done\n", 0), "pnpm test") == "unknown"
    assert diagnosis.result_for(_row("Error: boom\n", 1), "npm test") == "unknown"


JEST_ZERO_FAIL = "Tests:       1 failed, 8 passed, 9 total\n"
VITEST_ZERO_FAIL = " Test Files  1 failed (1)\n      Tests  1 failed | 8 passed (9)\n"


@pytest.mark.parametrize("output", [JEST_ZERO_FAIL, VITEST_ZERO_FAIL])
def test_a_reported_failure_is_never_a_pass_whatever_the_script_returned(output: str) -> None:
    assert diagnosis.result_for(_row(output, 0), "npm test") == "failed"


@pytest.mark.parametrize(
    "output",
    [
        "Tests:       3 passed, 3 total\n...\nTests:       1 failed, 2 passed, 3 total\n",
        " Test Files  1 passed (1)\n      Tests  3 passed (3)\n...\n Test Files  1 failed (1)\n      Tests  1 failed | 2 passed (3)\n",
        "      Tests  3 passed (3)\n...\nTests:       1 failed, 2 passed, 3 total\n",
    ],
)
@pytest.mark.parametrize("stderr", [False, True])
def test_a_later_failing_summary_is_not_hidden_by_an_earlier_passing_one(output: str, stderr: bool) -> None:
    assert diagnosis.result_for(_row(output, 0, stderr=stderr), "npm test") == "failed"


def test_two_passing_summaries_still_pass() -> None:
    output = "Tests:       3 passed, 3 total\n...\nTests:       2 passed, 2 total\n"
    assert diagnosis.result_for(_row(output, 0), "npm test") == "passed"
