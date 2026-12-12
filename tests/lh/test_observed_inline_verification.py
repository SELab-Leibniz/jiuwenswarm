# Copyright (c) 2026 Chrys. All rights reserved.

"""What a public check that carries its own program proves, observed for real.

These tests build no Work and call no model. Every command here is executed the
way Core's check runner executes one -- one shell, both streams captured, its
own exit status -- against a small module written into a disposable checkout,
and the row that run produced is handed to the frozen diagnosis module. So the
inputs are real commands, the outputs are real program output, and what is
asserted is the account the module gives of them.

The commands are the forms a public review writes by hand: a program on the
interpreter's standard input, a program in a ``-c`` argument, a program that
ends itself on a comparison of its own, a test framework started inside such a
program, another runtime's inline program, a shell constraint and a tool that
has to start.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from jiuwenswarm.lh import verification_diagnosis as diagnosis

MODULE = "summing.py"
SUMMING = (
    "def total(values):\n"
    '    """The sum of the given values."""\n'
    "    return sum(values)\n"
)
DELIVERED_SCRIPT = "report.py"
REPORT = "from summing import total\n\nprint('total', total([1, 2]))\n"
TESTS = "suite"
TEST_FILE = "test_total.py"
IMPORTED = "from summing import total\n"
NO_PYTHON3 = shutil.which("python3") is None
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="another runtime's inline program needs node")


def heredoc(body: str, interpreter: str = "python3") -> str:
    """A check that hands its whole program to the interpreter's standard input."""
    return interpreter + " - <<'CHECK'\n" + body + "CHECK"


def case(body: str) -> str:
    """A unittest program, for a check that runs it or hands it to the runner."""
    return "import unittest\n\n" + IMPORTED + "\n\n" + body


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A checkout holding the module under test, a delivered script and a test file."""
    (tmp_path / MODULE).write_text(SUMMING)
    (tmp_path / DELIVERED_SCRIPT).write_text(REPORT)
    suite = tmp_path / TESTS
    suite.mkdir()
    (suite / TEST_FILE).write_text(
        case(
            "class Later(unittest.TestCase):\n"
            "    @unittest.skip('later')\n"
            "    def test_total(self):\n"
            "        self.assertEqual(total([1, 2]), 3)\n"
        )
    )
    return tmp_path


def observed(checkout: Path, command: str) -> dict[str, Any]:
    """One real run of this command, in the row shape Core's check runner records."""
    process = subprocess.run(
        command,
        shell=True,
        cwd=checkout,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    return {
        "name": "suite-check1",
        "source": "supplied",
        "command": command,
        "status": "passed" if process.returncode == 0 else "failed",
        "exit_code": process.returncode,
        "stdout_tail": process.stdout[-12000:],
        "stderr_tail": process.stderr[-12000:],
    }


def diagnosed(checkout: Path, command: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    """The row of one real run, the evidence read from it and the result it gives."""
    row = observed(checkout, command)
    return row, diagnosis.evidence(row, command), diagnosis.result_for(row, command)


pytestmark = pytest.mark.skipif(NO_PYTHON3, reason="python3 is not on the search path")


# -- a program that checked nothing -----------------------------------------


def test_a_program_that_only_imports_and_prints_is_not_a_pass(checkout):
    # Exit status zero says this program ran to its end. Importing a module and
    # printing something is not a behaviour it checked.
    command = heredoc("import summing\nprint('module imported')\n")
    row, evidence, result = diagnosed(checkout, command)

    assert (row["exit_code"], row["stdout_tail"]) == (0, "module imported\n")
    assert evidence["stage"] == "shell"
    assert evidence["assertion_executed"] is False
    assert (evidence["test_evidence"], evidence["empty"]) == (False, True)
    assert evidence["inline_without_assertion"] is True
    assert result == "unknown"


@pytest.mark.parametrize(
    ("label", "body"),
    [
        # The word in a string the program prints.
        ("printed", "print('assert the total is 3')\n"),
        # The word in a comment.
        ("commented", "# assert total([1, 2]) == 3 once it is written\nprint('pending')\n"),
        # An assertion under a condition that is false in this run.
        ("conditional", "strict = False\nif strict:\n    assert total([1, 2]) == 4\n"),
        # An assertion in a function nobody called.
        ("uncalled", "def check():\n    assert total([1, 2]) == 4\n"),
        # An assertion in a handler that nothing raised into.
        ("handler", "try:\n    pass\nexcept ValueError:\n    assert total([1, 2]) == 4\n"),
        # A comparison written after the program has already ended itself.
        ("after_exit", "import sys\nsys.exit(0)\nassert total([1, 2]) == 4\n"),
    ],
)
def test_an_assertion_the_run_never_executed_is_not_a_pass(checkout, label, body):
    command = heredoc(IMPORTED + body)
    row, evidence, result = diagnosed(checkout, command)

    # The command does carry the word, and this run did end with status zero.
    assert "assert" in command and row["exit_code"] == 0
    assert evidence["assertion_executed"] is False
    assert (evidence["stage"], evidence["empty"]) == ("shell", True)
    assert result == "unknown", label


def test_an_interpreter_with_assertions_turned_off_proves_no_assertion(checkout):
    # The program is written as an assertion that must fail; the interpreter it
    # is given to compiles the statement out, so the run says nothing about it.
    command = heredoc(IMPORTED + "assert total([1, 2]) == 4\n", interpreter="python3 -O")
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0 and row["stderr_tail"] == ""
    assert evidence["assertion_executed"] is False
    assert result == "unknown"


# -- a program whose assertion did execute ----------------------------------


def test_a_top_level_assertion_that_held_is_a_pass(checkout):
    command = heredoc(IMPORTED + "assert total([1, 2]) == 3\n")
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert evidence["stage"] == "assertions"
    assert evidence["assertion_executed"] is True
    assert result == "passed"


def test_an_assertion_after_statements_that_run_in_order_is_a_pass(checkout):
    # Imports, an assignment and a call come before it; each of them runs and
    # the assertion after them runs too.
    command = heredoc(
        IMPORTED
        + "values = [1, 2, 3]\n"
        "print('checking', values)\n"
        "assert total(values) == 6, 'the sum of the values'\n"
    )
    row, evidence, result = diagnosed(checkout, command)

    assert (row["exit_code"], row["stdout_tail"]) == (0, "checking [1, 2, 3]\n")
    assert evidence["assertion_executed"] is True
    assert result == "passed"


def test_a_top_level_assertion_that_failed_is_the_checks_failure(checkout):
    command = heredoc(IMPORTED + "assert total([1, 2]) == 4, 'the task asks for four'\n")
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] != 0
    assert "AssertionError" in row["stderr_tail"]
    assert evidence["stage"] == "assertions"
    assert evidence["assertion_executed"] is True
    assert "the task asks for four" in evidence["observed_difference"]
    assert result == "failed"


def test_an_assertion_that_ran_from_a_branch_and_failed_is_still_a_failure(checkout):
    # The assertion is under a condition, and this run took it: what the run
    # printed is an assertion failure, and that is what it is answered with.
    command = heredoc(IMPORTED + "strict = True\nif strict:\n    assert total([1, 2]) == 4\n")
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] != 0 and "AssertionError" in row["stderr_tail"]
    assert evidence["assertion_executed"] is True
    assert result == "failed"


def test_an_assertion_the_command_argument_carries_is_read_the_same_way(checkout):
    held = "python3 -c 'from summing import total; assert total([1, 2]) == 3'"
    printed = "python3 -c 'from summing import total; print(total([1, 2]))'"
    held_row, held_evidence, held_result = diagnosed(checkout, held)
    printed_row, printed_evidence, printed_result = diagnosed(checkout, printed)

    assert held_row["exit_code"] == printed_row["exit_code"] == 0
    assert (held_evidence["assertion_executed"], held_result) == (True, "passed")
    assert (printed_evidence["assertion_executed"], printed_result) == (False, "unknown")


# -- a program whose own exit status is its comparison ----------------------


@pytest.mark.parametrize(
    ("label", "program"),
    [
        ("sys_exit", "import sys\nfrom summing import total\nsys.exit(0 if total([1, 2]) == 3 else 1)"),
        ("raised", "from summing import total\nraise SystemExit(0 if total([1, 2]) == 3 else 1)"),
    ],
)
def test_a_program_that_ends_on_its_own_comparison_asserted_it(checkout, label, program):
    # No assertion statement and no runner: the program computes a comparison
    # and makes its own exit status that comparison's result, which is exactly
    # what this check measures.
    command = "python3 -c " + repr(program.replace("\n", "; "))
    row, evidence, result = diagnosed(checkout, command)

    assert (row["exit_code"], row["stdout_tail"], row["stderr_tail"]) == (0, "", "")
    assert evidence["stage"] == "assertions"
    assert evidence["assertion_executed"] is True
    assert evidence.get("inline_without_assertion") is None
    assert result == "passed", label


def test_a_branch_that_compares_and_then_ends_the_program_asserted_it(checkout):
    # The condition is evaluated whatever it decides, and the branch it guards
    # ends the run with a failing status: the exit status of this program is
    # that comparison's answer. It is the same check as ``sys.exit(0 if ...)``,
    # written the way a public review writes one for a shell.
    command = heredoc(
        "import sys\n"
        + IMPORTED
        + "if total([1, 2]) != 3:\n"
        "    print('the total is wrong', file=sys.stderr)\n"
        "    sys.exit(2)\n"
    )
    row, evidence, result = diagnosed(checkout, command)

    assert (row["exit_code"], row["stderr_tail"]) == (0, "")
    assert evidence["stage"] == "assertions"
    assert evidence["assertion_executed"] is True
    assert result == "passed"


def test_a_condition_the_run_evaluated_but_never_answered_with_is_not_a_pass(checkout):
    # The comparison did execute, and nothing of this run says what it found:
    # the program prints and ends with status zero either way.
    command = heredoc(IMPORTED + "if total([1, 2]) == 3:\n    print('the total holds')\n")
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert evidence["assertion_executed"] is False
    assert evidence["inline_without_assertion"] is True
    assert result == "unknown"


def test_the_same_comparison_that_does_not_hold_ends_non_zero(checkout):
    # The comparison ran and did not hold, and the program printed nothing about
    # it: the status is not read as an assertion result of its own, and the run
    # is not called a pass either.
    command = "python3 -c 'import sys; from summing import total; sys.exit(0 if total([1, 2]) == 4 else 1)'"
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 1
    assert evidence["stage"] == "assertions"
    assert evidence["assertion_executed"] is False
    assert result == "unknown"


# -- a framework started inside the program ---------------------------------


def test_an_all_skipped_inline_run_is_read_from_its_report_not_its_text(checkout):
    # The program's only test is skipped. Its text contains the assertion that
    # test would have made, and the run's own report says it executed nothing.
    command = heredoc(
        case(
            "class Later(unittest.TestCase):\n"
            "    @unittest.skip('later')\n"
            "    def test_total(self):\n"
            "        self.assertEqual(total([1, 2]), 4)\n\n\n"
            "unittest.main(argv=['check'], exit=False)\n"
        )
    )
    row, evidence, result = diagnosed(checkout, command)

    assert "assertEqual" in command and row["exit_code"] == 0
    assert "OK (skipped=1)" in row["stderr_tail"]
    # The framework named itself in its report, so its counts are what is read.
    assert diagnosis.reported_runner(row["stdout_tail"], row["stderr_tail"]) == "unittest"
    assert (evidence["runner"], evidence["runner_named_by"]) == ("unittest", "output")
    assert (evidence["tests_reported"], evidence["tests_executed"], evidence["tests_skipped"]) == (1, 0, 1)
    # It reached its tests; none of them executed an assertion.
    assert evidence["stage"] == "tests"
    assert (evidence["empty"], evidence["assertion_executed"]) == (True, False)
    assert result == "unknown"


def test_an_inline_run_with_no_test_at_all_is_not_a_pass(checkout):
    command = heredoc(case("unittest.main(argv=['check'], exit=False)\n"))
    row, evidence, result = diagnosed(checkout, command)

    assert "Ran 0 tests" in row["stderr_tail"]
    assert evidence["runner"] == "unittest"
    assert (evidence["tests_reported"], evidence["tests_executed"]) == (0, 0)
    assert (evidence["empty"], evidence["test_evidence"]) == (True, False)
    assert result == "unknown"


def test_an_inline_run_that_executed_its_tests_is_answered_by_them(checkout):
    passing = heredoc(
        case(
            "class Total(unittest.TestCase):\n"
            "    def test_total(self):\n"
            "        self.assertEqual(total([1, 2]), 3)\n\n\n"
            "unittest.main(argv=['check'], exit=False)\n"
        )
    )
    failing = heredoc(
        case(
            "class Total(unittest.TestCase):\n"
            "    def test_total(self):\n"
            "        self.assertEqual(total([1, 2]), 4)\n\n\n"
            "unittest.main(argv=['check'])\n"
        )
    )
    green_row, green, green_result = diagnosed(checkout, passing)
    red_row, red, red_result = diagnosed(checkout, failing)

    assert (green_row["exit_code"], red_row["exit_code"]) == (0, 1)
    assert (green["tests_executed"], green["tests_passed"], green["tests_failed"]) == (1, 1, 0)
    assert (green["empty"], green_result) == (False, "passed")
    assert (red["tests_executed"], red["tests_passed"], red["tests_failed"]) == (1, 0, 1)
    assert red["stage"] == "assertions" and red["assertion_executed"] is True
    assert "3 != 4" in red["observed_difference"]
    assert red_result == "failed"


def test_a_test_that_could_not_reach_its_assertion_is_still_the_runs_failure(checkout):
    # The framework ran the test and the test could not get to its assertion:
    # its report counts an error, not a failure, and the run names the cause.
    # Nothing was asserted here, and the program this command carries is the
    # one that did not get there, so the author is handed it.
    command = heredoc(
        case(
            "class Total(unittest.TestCase):\n"
            "    def test_total(self):\n"
            "        from summing import average\n"
            "        self.assertEqual(average([1, 3]), 2)\n\n\n"
            "unittest.main(argv=['check'])\n"
        )
    )
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] != 0 and "FAILED (errors=1)" in row["stderr_tail"]
    assert (evidence["tests_executed"], evidence["tests_failed"]) == (1, 0)
    assert (evidence["empty"], evidence["assertion_executed"]) == (True, False)
    assert evidence["startup_evidence"] is True
    # The cause is the run's own first error line, and the import that failed
    # is in the output the author is handed with it.
    assert evidence["first_cause"].startswith("ERROR: test_total")
    assert "ImportError" in row["stderr_tail"]
    assert result == "failed"


def test_a_framework_started_in_the_program_ends_the_run_with_its_own_status(checkout):
    # ``unittest.main`` without ``exit=False`` ends the program itself. The
    # report is still what says what ran.
    command = heredoc(
        case(
            "class Later(unittest.TestCase):\n"
            "    @unittest.skip('later')\n"
            "    def test_total(self):\n"
            "        self.assertEqual(total([1, 2]), 3)\n\n\n"
            "unittest.main(argv=['check'])\n"
        )
    )
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert (evidence["tests_skipped"], evidence["empty"]) == (1, True)
    assert result == "unknown"


# -- another runtime's inline program ---------------------------------------


@needs_node
@pytest.mark.parametrize(
    ("label", "program"),
    [
        # The word in a string the program prints.
        ("printed", "console.log('assert should run')"),
        # A comparison under a condition that is false in this run.
        ("unreached", "if (false) require('node:assert').strictEqual(1, 2)"),
    ],
)
def test_another_runtimes_program_is_not_read_from_the_word_it_carries(checkout, label, program):
    # This module does not read a JavaScript program, so nothing in its text is
    # evidence that a comparison executed. No framework reported for it and
    # nothing it printed names a comparison: the run stays unverified.
    command = 'node -e "' + program + '"'
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert evidence["assertion_executed"] is False
    assert evidence["inline_without_assertion"] is True
    assert result == "unknown", label


@needs_node
def test_another_runtimes_program_that_ends_on_its_comparison_asserted_it(checkout):
    command = 'node -e "process.exit(2 + 2 === 4 ? 0 : 1)"'
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert evidence["assertion_executed"] is True
    assert result == "passed"


@needs_node
@pytest.mark.parametrize(("label", "expected", "sum_"), [("passes", "passed", "4"), ("fails", "failed", "5")])
def test_a_framework_another_runtime_started_is_read_from_its_report(checkout, label, expected, sum_):
    # The command names no runner; the framework the program started printed its
    # own counts, and those counts are what decide the run.
    command = (
        "node --input-type=module -e \"import test from 'node:test'; "
        "import assert from 'node:assert/strict'; "
        "test('a real comparison', () => assert.equal(2 + 2, " + sum_ + "));\""
    )
    row, evidence, result = diagnosed(checkout, command)

    assert (evidence["runner"], evidence["runner_named_by"]) == ("node-test", "output")
    assert (evidence["tests_reported"], evidence["tests_executed"]) == (1, 1)
    assert evidence["empty"] is False
    assert result == expected, label


# -- the declared runner, and commands whose own status is the check --------


@pytest.mark.parametrize(
    ("label", "pattern"),
    [("all_skipped", TEST_FILE), ("no_test_file", "test_absent.py")],
)
def test_the_declared_runner_keeps_the_answer_it_already_gave(checkout, label, pattern):
    # The same observation through the runner named on the command line: a
    # file whose only test is skipped, and a pattern that matches no file.
    command = f"python3 -m unittest discover -s {TESTS} -p '{pattern}'"
    row, evidence, result = diagnosed(checkout, command)

    assert diagnosis.runner_of(command) == "unittest"
    assert (evidence["runner"], evidence["runner_named_by"]) == ("unittest", "command")
    assert evidence["empty"] is True
    assert evidence["assertion_executed"] is False
    assert result == "unknown", label


def test_a_declared_runner_that_could_not_import_is_left_to_the_comparison(checkout):
    # The project's own test entry, and a module of the project it cannot
    # import. The command named the runner, so this is a fault before the
    # project's tests: the baseline comparison answers for it, and this run on
    # its own is no evidence about the candidate.
    (checkout / TESTS / "test_broken.py").write_text("import absent_module_xyz\n")
    command = f"python3 -m unittest discover -s {TESTS} -p 'test_broken.py'"
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] != 0 and "absent_module_xyz" in row["stderr_tail"]
    assert evidence["collection"] == "failed"
    assert evidence.get("startup_evidence") is None
    assert result == "unknown"


@pytest.mark.parametrize(
    ("label", "command"),
    [
        # An explicit constraint on the checkout: its own status is the check.
        ("constraint", f"test -f {MODULE}"),
        # A compilation that has to succeed.
        ("compile", f"python3 -m py_compile {MODULE}"),
        # A tool that has to start.
        ("tool_start", "python3 --version"),
        # A shell check that reads an interpreter's output and compares it.
        ("shell_comparison", "test \"$(python3 -c 'from summing import total; print(total([1, 2]))')\" = 3"),
        # A program the command writes into the checkout and then runs.
        ("written_program", "cat > probe.py <<'CHECK'\nfrom summing import total\nassert total([1, 2]) == 3\nCHECK\npython3 probe.py"),
    ],
)
def test_a_command_whose_own_status_is_the_check_still_passes(checkout, label, command):
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert evidence.get("inline_without_assertion") is None
    assert evidence["verification_observed"] is True
    assert result == "passed", label


@pytest.mark.parametrize(
    ("label", "command"),
    [
        # A command that writes its own argument and nothing else.
        ("printed_text", "printf 'nothing verified\\n'"),
        # The same, with the words of a compiler and of a build module in the
        # text it writes: what a step carries is not what it runs.
        ("printed_compiler", "printf 'gcc --version\\n'"),
        ("printed_module", "printf 'a summary; compileall\\n'"),
        # A program of the checkout this module cannot read: it ran to its end,
        # and what it did there is not in the command.
        ("opaque_script", f"python3 {DELIVERED_SCRIPT}"),
    ],
)
def test_a_command_that_measured_nothing_this_module_can_name_is_not_a_pass(checkout, label, command):
    # Exit status zero says the command ended. These say nothing about the
    # behaviour the check covers, so they are not read as a pass.
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert evidence["checked_operation"] is None
    assert evidence["verification_observed"] is False
    assert result == "unknown", label


def test_an_inline_test_with_an_empty_body_executed_nothing(checkout):
    # The framework really did run one test and really did not fail. The test's
    # body is empty, so neither its count nor the exit status is evidence that
    # the behaviour this check covers was measured.
    command = heredoc(
        case(
            "class Check(unittest.TestCase):\n"
            "    def test_total(self):\n"
            "        pass\n\n\n"
            "unittest.main(argv=['check'])\n"
        )
    )
    row, evidence, result = diagnosed(checkout, command)

    assert (row["exit_code"], "Ran 1 test" in row["stderr_tail"]) == (0, True)
    assert (evidence["runner"], evidence["tests_executed"]) == ("unittest", 1)
    assert (evidence["empty"], evidence["assertion_executed"]) == (True, False)
    assert evidence["verification_observed"] is False
    assert result == "unknown"


# -- a comparison the shell itself made -------------------------------------


@pytest.mark.parametrize(
    ("label", "expected", "wanted"),
    [("holds", "passed", "3"), ("does_not_hold", "failed", "4")],
)
def test_a_comparison_the_shell_made_is_its_own_verdict(checkout, label, expected, wanted):
    # The check reads what the product printed and compares it. The shell's
    # ``test`` returns zero when the condition holds and one when it does not,
    # and that status is the whole result: such a command prints no operands of
    # its own, and none are invented here.
    command = (
        "test \"$(python3 -c \"from summing import total; print(total([1, 2]))\")\" = " + wanted
    )
    row, evidence, result = diagnosed(checkout, command)

    assert (row["exit_code"], row["stdout_tail"], row["stderr_tail"]) == (0 if wanted == "3" else 1, "", "")
    assert evidence["checked_operation"] == "constraint"
    assert (evidence["stage"], evidence["assertion_executed"]) == ("assertions", True)
    assert result == expected, label
    if expected == "failed":
        # What the author is handed says what was observed and no more.
        assert evidence["observed_difference"] == (
            "the registered comparison of this check returned 1: the condition does not hold "
            "(the command printed no operands)"
        )
        assert evidence["first_cause"] == evidence["observed_difference"]


def test_a_comparison_that_could_not_be_made_is_not_an_assertion_failure(checkout):
    # ``test`` answers a condition with zero or one; a status of two is that
    # program refusing the comparison, which says nothing about the product.
    command = "test -f"
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0 or row["exit_code"] > 1
    if row["exit_code"] > 1:
        assert evidence["assertion_executed"] is not True
        assert result == "unknown"


# -- what the readers themselves recognize ----------------------------------


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # The shell's own predicates and comparisons.
        ("test -f summing.py", "constraint"),
        ("[ -f summing.py ]", "constraint"),
        ("test \"$(python3 -c 'print(1); print(2)')\" = 3", "constraint"),
        ("grep -q 'total' summing.py", "comparison"),
        ("cmp expected.txt observed.txt", "comparison"),
        ("git diff --exit-code", "constraint"),
        # A build, a compile and a static check of the tree under test.
        ("python3 -m py_compile summing.py", "build"),
        ("node --check src/index.js", "build"),
        ("npm run build", "build"),
        ("cargo build --locked", "build"),
        ("make", "build"),
        # A tool asked for nothing but its own identity.
        ("python3 --version", "tool_start"),
        ("./node_modules/.bin/tinytest --version", "tool_start"),
        # The last step is what the shell returns the status of.
        ("mkdir -p build && test -f summing.py", "constraint"),
        ("test -f summing.py && printf 'done\\n'", None),
        # Text a word carries is not a program the step runs.
        ("printf 'gcc --version\\n'", None),
        ("printf 'a summary; compileall\\n'", None),
        ("echo \"make -C build\"", None),
        ("python3 -c 'import make; make.build()'", None),
        # An opaque program of the checkout, and one given its program here.
        ("python3 report.py", None),
        ("python3 - <<'CHECK'\nassert 1\nCHECK", None),
        # The environment a step is given is not the program it runs.
        ("PYTHONPATH=. test -f summing.py", "constraint"),
        ("env PYTHONPATH=. python3 --version", "tool_start"),
    ],
)
def test_the_verdict_a_command_names_is_read_from_the_words_it_runs(command, expected):
    assert diagnosis.checked_operation(command) == expected


@pytest.mark.parametrize(
    ("command", "inline", "program"),
    [
        ("python3 - <<'CHECK'\nassert 1\nCHECK", True, "assert 1\n"),
        ("python3.13 - <<'CHECK'\nassert 1\nCHECK", True, "assert 1\n"),
        ("/usr/bin/python3 -c 'assert 1'", True, "assert 1"),
        ("python3 -I -c 'assert 1'", True, "assert 1"),
        # Assertions compiled out: an inline program, and not one that is read.
        ("python3 -O -c 'assert 1'", True, None),
        # A here-document the shell rewrites before Python reads it.
        ("python3 - <<CHECK\nassert '$HOME'\nCHECK", True, None),
        # Another runtime's inline program: not a Python program.
        ("node -e \"require('assert').ok(1)\"", True, None),
        # The interpreter is not what this command runs.
        ("python3 report.py", False, None),
        ("test -f summing.py", False, None),
        # The inline program is one step of a shell check, not the check.
        ("set -e\nresult=$(python3 -c 'print(4)')\ntest \"$result\" = 4", False, None),
        ("test \"$(python3 -c 'print(4)')\" = 4", False, None),
        # A here-document the shell gives to another command.
        ("cat > probe.py <<'CHECK'\nassert 1\nCHECK\npython3 probe.py", False, None),
    ],
)
def test_the_commands_own_program_is_recognized_only_where_it_is_the_command(command, inline, program):
    assert diagnosis.inline_program(command) is inline
    assert diagnosis.inline_python(command) == program


@pytest.mark.parametrize(
    ("label", "output", "expected"),
    [
        ("unittest", "Ran 2 tests in 0.004s\n\nOK\n", "unittest"),
        ("unittest_skipped", "Ran 1 test in 0.000s\n\nOK (skipped=1)\n", "unittest"),
        ("pytest_session", "==== test session starts ====\ncollected 2 items\n", "pytest"),
        ("pytest_collected", "collected 0 items\n\nno tests ran in 0.01s\n", "pytest"),
        # A project's own tool reporting its own counts is not one of these
        # frameworks, and its command is what says what it is.
        ("project_tool", "ok - a caller suffix\n1 passed, 0 failed\n", None),
        ("plain_output", "total 3\nnothing asserted\n", None),
        ("mentions_tests", "running the tests for this package\n", None),
    ],
)
def test_only_a_frameworks_own_report_names_it_in_the_output(label, output, expected):
    assert diagnosis.reported_runner(output, "") == expected, label
    assert diagnosis.reported_runner("", output) == expected, label


# -- a Go test run, as ``go test`` reports it --------------------------------


def go_row(command: str, exit_code: int, output: str) -> dict[str, Any]:
    """A recorded ``go test`` row; Go itself is not needed to read its report."""
    return {
        "name": "suite-check1",
        "source": "supplied",
        "command": command,
        "status": "passed" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "stdout_tail": output,
        "stderr_tail": "",
    }


@pytest.mark.parametrize(
    ("label", "exit_code", "output", "expected"),
    [
        # Verbose: one verdict line per top-level test; subtests are indented.
        (
            "verbose_pass",
            0,
            "=== RUN   TestSum\n=== RUN   TestSum/pair\n    --- PASS: TestSum/pair (0.00s)\n"
            "--- PASS: TestSum (0.00s)\nPASS\nok  \texample.com/sum\t0.004s\n",
            "passed",
        ),
        (
            "verbose_fail",
            1,
            "=== RUN   TestSum\n    sum_test.go:9: got 4, want 3\n--- FAIL: TestSum (0.00s)\nFAIL\n"
            "FAIL\texample.com/sum\t0.004s\nFAIL\n",
            "failed",
        ),
        # Not verbose: the package line is the runner's whole report.
        ("package_ok", 0, "ok  \texample.com/sum\t0.004s\n", "passed"),
        ("package_cached", 0, "ok  \texample.com/sum\t(cached)\n", "passed"),
        # Nothing matched ``-run``, or the package has no test file.
        ("nothing_matched", 0, "ok  \texample.com/sum\t0.004s [no tests to run]\n", "unknown"),
        ("no_test_files", 0, "?   \texample.com/sum\t[no test files]\n", "unknown"),
        # Every test skipped.
        ("all_skipped", 0, "--- SKIP: TestSum (0.00s)\nPASS\nok  \texample.com/sum\t0.004s\n", "unknown"),
    ],
)
def test_a_go_test_run_is_answered_by_its_own_report(label, exit_code, output, expected):
    command = "go test -count=1 -run '^TestSum$' ./sum/"
    row = go_row(command, exit_code, output)

    assert diagnosis.evidence(row, command)["runner"] == "go-test"
    assert diagnosis.result_for(row, command) == expected, label


def test_a_probe_line_that_says_ok_is_not_a_go_package_report():
    command = "go test ./sum/ -run TestSum"
    row = go_row(command, 0, "ok control: strict decoding rejects an unknown field\n")

    assert diagnosis.result_for(row, command) == "unknown"


# -- a shell script that checks what it ran ---------------------------------


SHELL_PROBE = (
    "python3 report.py > out.txt\n"
    "if ! grep -q 'total 3' out.txt; then\n"
    "  echo 'FAIL: the report does not show the total'\n"
    "  exit 1\n"
    "fi\n"
    "[ \"$(wc -l < out.txt)\" -eq 1 ] || { echo 'FAIL: one line expected'; exit 1; }\n"
    "echo 'PASS: report total'\n"
)


@pytest.mark.parametrize(
    ("label", "command"),
    [
        ("if_and_or", SHELL_PROBE),
        # The suite's form for a script that needs Bash.
        ("bash_c", "exec /bin/bash -c " + __import__("shlex").quote("set -euo pipefail\n" + SHELL_PROBE)),
        # Bash reading the whole script from a here-document.
        ("bash_heredoc", "bash <<'SH'\n" + SHELL_PROBE + "SH"),
        # The failing exit is a function of the script.
        (
            "function",
            "fail() { echo \"FAIL: $*\"; exit 1; }\n"
            "python3 report.py > out.txt\n"
            "grep -q 'total 3' out.txt || fail 'the report does not show the total'\n"
            "echo PASS",
        ),
        # A ``case`` whose fallback arm fails.
        (
            "case",
            "out=$(python3 report.py)\n"
            "case \"$out\" in\n"
            "  *'total 3'*) ;;\n"
            "  *) echo 'FAIL: wrong total'; exit 1 ;;\n"
            "esac\n"
            "echo PASS",
        ),
    ],
)
def test_a_shell_script_that_exits_non_zero_on_its_own_check_asserted_it(checkout, label, command):
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0, row
    assert diagnosis.shell_exits_on_a_check(command), label
    assert (evidence["stage"], evidence["assertion_executed"]) == ("assertions", True)
    assert result == "passed", label


def test_the_same_shell_check_that_does_not_hold_is_not_a_pass(checkout):
    command = SHELL_PROBE.replace("total 3", "total 4")
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 1
    assert result != "passed"


@pytest.mark.parametrize(
    ("label", "command"),
    [
        # Constants the script wrote itself: nothing of the tree was run.
        ("constants", "[ 1 -eq 1 ] || exit 1\necho PASS"),
        ("assigned", "x=3\nif [ \"$x\" -ne 3 ]; then echo FAIL; exit 1; fi\necho PASS"),
        ("function", "fail() { echo \"$*\"; exit 1; }\n[ a = a ] || fail no\n# python3 report.py\necho PASS"),
        # A failing exit that guards no check: only a directory change.
        ("unguarded", "cd . || exit 1\npython3 report.py"),
        # The words are only text the script prints.
        ("printed", "echo 'grep -q total out || exit 1'\npython3 report.py"),
    ],
)
def test_a_shell_script_that_checked_nothing_it_ran_is_not_a_pass(checkout, label, command):
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert not diagnosis.shell_exits_on_a_check(command), label
    assert result == "unknown", label


@pytest.mark.parametrize(
    ("command", "script"),
    [
        ("exec /bin/bash -c 'test -f x'", "test -f x"),
        ("exec /bin/bash -e -c 'test -f x'", "test -f x"),
        ("bash <<'SH'\ntest -f x\nSH", "test -f x\n"),
        ("test -f x", "test -f x"),
        ("bash run.sh", "bash run.sh"),
    ],
)
def test_the_script_is_read_without_the_shell_chosen_to_run_it(command, script):
    assert diagnosis.script_of(command) == script


# -- a program in another language that ends itself on its comparison --------


def test_a_go_program_that_exits_non_zero_on_its_comparison_asserted_it():
    # The program is written into the checkout and run; it ends with status one
    # when what it got is not what it wants.
    command = (
        "cat > probe/main.go <<'GO'\n"
        "package main\n\n"
        "import (\n\t\"fmt\"\n\t\"os\"\n\n\t\"example.com/sum\"\n)\n\n"
        "func main() {\n"
        "\tif got := sum.Total(1, 2); got != 3 {\n"
        "\t\tfmt.Fprintf(os.Stderr, \"FAIL: got %d, want 3\\n\", got)\n"
        "\t\tos.Exit(1)\n"
        "\t}\n"
        "\tfmt.Println(\"PASS\")\n"
        "}\n"
        "GO\n"
        "go run ./probe"
    )
    row = go_row(command, 0, "PASS\n")

    assert diagnosis.result_for(row, command) == "passed"
    printing = command.replace("\t\tos.Exit(1)\n", "")
    assert diagnosis.result_for(go_row(printing, 0, "PASS\n"), printing) == "unknown"


# -- a Python program read past statements that cannot end it with success ---


@pytest.mark.parametrize(
    ("label", "body", "expected"),
    [
        # A loop, a definition and a guard that can only fail come first.
        (
            "loop_def_guard",
            "import sys\n"
            "for name in ('summing',):\n"
            "    if not name:\n"
            "        break\n"
            "def values():\n"
            "    return [1, 2]\n"
            "if not values():\n"
            "    raise SystemExit('FATAL: no values %r' % (values(),))\n"
            + IMPORTED
            + "assert total(values()) == 3\n",
            "passed",
        ),
        # The loop could end the run with status zero before the assertion.
        (
            "loop_may_succeed",
            "import sys\nfor item in [1]:\n    sys.exit(0)\n" + IMPORTED + "assert total([1, 2]) == 3\n",
            "unknown",
        ),
        # A branch that is not a comparison could end it with status zero.
        (
            "branch_may_succeed",
            "import sys\nquick = False\nif quick:\n    sys.exit(0)\n" + IMPORTED + "assert total([1, 2]) == 3\n",
            "unknown",
        ),
        (
            "bare_system_exit",
            "for item in [1]:\n    raise SystemExit\n" + IMPORTED + "assert total([1, 2]) == 3\n",
            "unknown",
        ),
    ],
)
def test_an_assertion_after_statements_that_could_only_fail_is_reached(checkout, label, body, expected):
    command = heredoc(body)
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert result == expected, label


# -- forms that only look like a passed check -------------------------------


@pytest.mark.parametrize(
    ("label", "command", "output"),
    [
        # Another package's test binary never built; the pipe hides its status.
        ("go_build_failed", "go test ./... | cat", "ok  \ta\t0.01s\nFAIL\tb [build failed]\nFAIL\n"),
        # A probe's own line, not ``go test``'s package report.
        ("go_ok_word", "go test ./p", "ok control: 1st case\n"),
        # A check in a function the script never calls.
        ("uncalled_function", "check() { grep -q x /dev/null || exit 1; }\ngo version\necho ok", "ok\n"),
        # A parameter expansion is not a program.
        ("expansion", "x=1; [ ${x} -eq 1 ] || exit 1", ""),
        # The script ends with status zero before its check.
        ("early_exit", "bash -c 'exit 0; test -f missing'", ""),
        ("early_exit_plain", "exit 0; test -f missing", ""),
        ("skip_branch", "if [ -n \"$SKIP\" ]; then exit 0; fi\n./bin/tool > out\ngrep -q x out || exit 1", ""),
        # ``bash -n`` reads the script and runs none of it.
        ("syntax_only", "bash -n -c 'test -f missing'", ""),
        # A function of the program that ends it with success before its assertion.
        ("python_skip_call", "python3 -c 'def skip(): raise SystemExit(0)\nskip()\nassert False'", ""),
        # Go source text that is only printed.
        ("printed_go_exit", "echo 'if x != y { os.Exit(1) }'", ""),
    ],
)
def test_a_run_that_only_looks_like_a_passed_check_is_not_a_pass(label, command, output):
    assert diagnosis.result_for(go_row(command, 0, output), command) == "unknown", label


def test_a_function_the_script_calls_carries_its_check():
    command = "check() { grep -q x out || exit 1; }\n./bin/tool > out\ncheck\necho ok"

    assert diagnosis.result_for(go_row(command, 0, "ok\n"), command) == "passed"


def test_a_bare_exit_after_a_failed_step_does_not_hide_the_last_step():
    # ``|| exit`` ends with the failing status of the step before it.
    assert diagnosis.checked_operation("cd build || exit\ntest -f out") == "constraint"


def test_a_failing_status_from_a_shell_check_is_read_as_before(checkout):
    # The script's own check did not hold and it printed nothing that names a
    # comparison: the run is no pass, and it is not called an executed assertion.
    command = "python3 report.py > out.txt\ngrep -q 'total 4' out.txt || exit 1"
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 1
    assert evidence["stage"] != "assertions"
    assert result == "unknown"


@pytest.mark.parametrize(
    ("label", "command", "output"),
    [
        # Only Go's final verdict line survived the truncation of the output.
        ("go_final_fail", "go test ./... | tail -n 2", "ok  \tb\t0.01s\nFAIL\n"),
        # ``-list`` names the tests and runs none of them.
        ("go_list", "go test -list . ./p", "TestSum\nok  \tp\t0.003s\n"),
        # The failing exit ends a subshell whose status a pipe discards.
        ("subshell_exit", "(grep -q x /dev/null || exit 1) | cat\n./bin/tool", ""),
        ("substitution_exit", "out=$(grep -q x /dev/null || exit 1)\n./bin/tool", ""),
        # ``bash -n`` on a here-document reads the script and runs none of it.
        ("syntax_only_heredoc", "bash -n <<'SH'\ntest -f missing\nSH", ""),
        # The last step runs only if the one before it failed.
        ("short_circuit", "bash -c 'true || test -f missing'", ""),
        # A function defined after a separator and never called.
        ("uncalled_after_separator", "set -e; check() { grep -q x /dev/null || exit 1; }\n./bin/tool", ""),
        # Go source that is only printed, never built or run.
        ("printed_go_heredoc", "cat <<'GO'\nif 1 != 2 { os.Exit(1) }\nGO", ""),
        # A function that calls a later one that ends the program with success.
        (
            "python_forward_skip",
            "python3 -c 'def main(): skip()\ndef skip(): raise SystemExit(0)\nmain()\nassert False'",
            "",
        ),
    ],
)
def test_a_run_whose_check_did_not_decide_its_status_is_not_a_pass(label, command, output):
    assert diagnosis.result_for(go_row(command, 0, output), command) == "unknown", label


def test_a_success_exit_in_an_uncalled_function_does_not_hide_a_failed_constraint():
    command = "skip() { exit 0; }\ntest -f missing"
    row = go_row(command, 1, "")

    assert diagnosis.checked_operation(command) == "constraint"
    assert diagnosis.result_for(row, command) == "failed"


def test_a_baseline_whose_tests_failed_did_not_pass():
    command = "go test ./... | cat"
    baseline = go_row(command, 0, "--- FAIL: TestX (0.00s)\nFAIL\tp\t0.001s\nFAIL\n")
    candidate = go_row(command, 0, "FAIL\tp [build failed]\nFAIL\n")
    record = diagnosis.compare(
        candidate_row=candidate,
        candidate_evidence=diagnosis.evidence(candidate, command),
        baseline_row=baseline,
        baseline_evidence=diagnosis.evidence(baseline, command),
        command=command,
        command_equal=True,
        cwd_equal=True,
        environment_equal=True,
        runner_equal=True,
    )

    assert diagnosis.result_for(baseline, command) == "failed"
    assert record["baseline_passed"] is False


# -- review round three ------------------------------------------------------


def test_a_probe_that_reports_its_own_failure_and_exits_zero_is_not_a_pass():
    # From a real run: the Go program returned early past its ``os.Exit(1)``,
    # printed its failure, and the shell around it went on to print PASS.
    command = (
        "cat > probe/main.go <<'GO'\n"
        "package main\n\n"
        "func main() {\n"
        "\tif err != nil {\n\t\tfail(\"decode\", err)\n\t\treturn\n\t}\n"
        "\tif bad != 0 {\n\t\tos.Exit(1)\n\t}\n"
        "}\n"
        "GO\n"
        "go run ./probe || { echo 'FAIL: probe'; exit 1; }\n"
        "echo PASS"
    )
    row = go_row(command, 0, "FAIL: decode: json: unknown field \"consistentHash\"\nPASS\n")

    assert diagnosis.result_for(row, command) == "unknown"


def test_a_check_in_a_function_run_inside_a_substitution_ends_only_that_subshell(checkout):
    command = (
        "check() { grep -q 'total 4' out.txt || { echo no; exit 1; }; }\n"
        "python3 report.py > out.txt\n"
        "out=$(check)\n"
        "echo \"$out\""
    )
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert result == "unknown"


def test_a_check_in_a_branch_the_run_may_not_have_taken_is_not_a_pass(checkout):
    command = (
        "if command -v absent_tool_xyz >/dev/null; then\n"
        "  absent_tool_xyz --json | grep -q total || exit 1\n"
        "else\n"
        "  echo skipped\n"
        "fi"
    )
    row, evidence, result = diagnosed(checkout, command)

    assert (row["exit_code"], row["stdout_tail"]) == (0, "skipped\n")
    assert result == "unknown"


def test_a_python_branch_that_only_skips_is_not_a_check(checkout):
    command = heredoc(
        "import shutil, subprocess, sys\n"
        "def report():\n"
        "    return subprocess.check_output(['absent_tool_xyz', 'report'])\n"
        "if shutil.which('absent_tool_xyz') is None:\n"
        "    sys.exit(0)\n"
        "assert b'total' in report()\n"
    )
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert result == "unknown"


def test_a_python_branch_that_succeeds_and_then_fails_otherwise_is_a_check(checkout):
    command = heredoc("import sys\n" + IMPORTED + "if total([1, 2]) == 3:\n    sys.exit(0)\nsys.exit(1)\n")
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert result == "passed"


@pytest.mark.parametrize(
    ("label", "command", "expected"),
    [
        ("or_neither", "test -f bin/report || test -f build/report", "failed"),
        ("or_first", f"test -f {MODULE} || test -f setup.py", "passed"),
        ("substitution_success_exit", "match=$(grep -m1 '^name=project' summing.py || exit 0); test -n \"$match\"", "failed"),
    ],
)
def test_a_shell_or_of_two_checks_is_still_a_check(checkout, label, command, expected):
    row, evidence, result = diagnosed(checkout, command)

    assert result == expected, label


def test_a_strict_script_that_stopped_before_its_last_step_did_not_fail_its_comparison(checkout):
    command = "exec /bin/bash -c " + __import__("shlex").quote(
        "set -euo pipefail; command -v absent_tool_xyz >/dev/null; test -f " + MODULE
    )
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 1
    assert evidence["assertion_executed"] is not True
    assert result != "failed"


def test_a_go_test_run_after_a_listing_keeps_its_failure():
    command = "go test -list . ./p && go test -v ./p"
    output = "TestSum\nok  \tp\t0.003s\n=== RUN   TestSum\n--- FAIL: TestSum (0.00s)\nFAIL\nFAIL\tp\t0.004s\n"
    row = go_row(command, 1, output)

    assert diagnosis.result_for(row, command) == "failed"


def test_a_wrapped_python_check_that_calls_its_own_check_function_passes(checkout):
    command = "bash -c " + __import__("shlex").quote(
        "python3 -c \"" + IMPORTED + "def check(): assert total([1, 2]) == 3\ncheck()\""
    )
    row, evidence, result = diagnosed(checkout, command)

    assert row["exit_code"] == 0
    assert result == "passed"
