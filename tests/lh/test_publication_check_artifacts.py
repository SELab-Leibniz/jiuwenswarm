"""Publication withholds the controller's own ``lh_checks`` regression checks.

A Worker is told to put a new regression check in a new ``lh_checks/``
directory and to give whatever it adds for it an ``lh_`` name. Core runs a
check only while its files sit in the candidate tree, so the candidate keeps
them; the caller does not receive them, nor the manifest entries inserted only
to run them: a Go package with a ``TestMain`` that builds the program, or a
Cargo ``[[test]]`` table that could replace the target Cargo infers from
``tests/<name>.rs``.

``lh_checks`` is the ownership mark; a Core registration is extra evidence.
Anything uncertain -- a moved baseline file, a command or file still
referring to the directory in any form, a manifest that does not return byte
for byte to the baseline -- publishes the candidate as it is, with the reason.
"""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from jiuwenswarm.channels.process_cli.machine_io import OneShotWriter
from jiuwenswarm.lh import check_artifacts, cli, publication, run_json
from jiuwenswarm.lh.check_artifacts import Registration, deliverable_tree
from jiuwenswarm.lh.controller import BenchmarkOutcome
from jiuwenswarm.lh.publication import apply_candidate
from jiuwenswarm.pact_core._runtime_serialization import decode, encode
from jiuwenswarm.pact_core.runtime import WorkRuntime
from jiuwenswarm.pact_core.runtime.checks import normalize_checks
from jiuwenswarm.pact_core.runtime.types import CandidateRef
from test_lh_run_json import _records, _run_doc, _support
from test_publication_submodule_checkout import _CONTRACT, _HOSTED_ARGUMENTS, Export, _git

_GO_MOD = "module example.com/demo\n\ngo 1.21\n"
_MAIN = 'package main\n\nfunc main() {\n\trun()\n}\n'
_MAIN_FIXED = 'package main\n\nfunc main() {\n\trun()\n\tspill()\n}\n'
_CARGO = (
    '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n\n'
    "[features]\n# Opt-in diagnostics.\nextra-checks = []\n\n"
    "# Runtime dependencies\n[target.'cfg(unix)'.dependencies]\nlibc = \"0.2\"\n\n"
    '[[bench]]\nname = "benches"\nharness = false\n'
)
_CARGO_TEST_TABLE = '[[test]]\nname = "lh_coredump"\npath = "lh_checks/coredump.rs"\n\n'
_PACKAGE = '{\n  "name": "demo",\n  "scripts": {\n    "test": "node --test"\n  }\n}\n'
# The Go check the scc run delivered: its own package, building the program.
_GO_CHECK = (
    "// Package checks contains public regression checks for the bounded memory mode.\n"
    "package checks\n\n"
    'import (\n\t"os"\n\t"os/exec"\n\t"testing"\n)\n\n'
    "func TestMain(m *testing.M) {\n"
    '\tbuild := exec.Command("go", "build", "-o", os.TempDir()+"/scc", ".")\n'
    '\tbuild.Dir = ".."\n\t_ = build.Run()\n\tos.Exit(m.Run())\n}\n'
)
_RUST_CHECK = "//! Public regression checks for opt-in coredump generation.\n#[test]\nfn coredump() {}\n"
# A check Core can run from the candidate checkout: it reads the candidate.
_SMOKE = '#!/bin/sh\ngrep -q "spill()" main.go\n'
_GO_FILES = ("lh_checks/bounded_memory_test.go", "lh_checks/smoke.sh")
_RUST_FILE = "crates/demo/lh_checks/coredump.rs"


def _caller(root: Path) -> Path:
    caller = root / "caller"
    files = {
        "go.mod": _GO_MOD,
        "main.go": _MAIN,
        "processor/processor.go": "package processor\n",
        "crates/demo/Cargo.toml": _CARGO,
        "crates/demo/src/lib.rs": "pub fn run() {}\n",
        "crates/demo/tests/existing.rs": "#[test]\nfn existing() {}\n",
        "web/package.json": _PACKAGE,
        "tools/lh_checks/lint.sh": "#!/bin/sh\nexit 0\n",
        "README.md": "demo\n",
    }
    for name, text in files.items():
        _write(caller, name, text)
    _git(caller, "init", "-q")
    _git(caller, "add", "-A")
    _git(caller, "commit", "-q", "-m", "base")
    return caller


def _write(workdir: Path, name: str, text: str) -> None:
    (workdir / name).parent.mkdir(parents=True, exist_ok=True)
    (workdir / name).write_text(text)


def _go_check(workdir: Path) -> None:
    """The scc shape under the new convention: a product change plus a new Go ``lh_checks`` package."""
    _write(workdir, "main.go", _MAIN_FIXED)
    _write(workdir, _GO_FILES[0], _GO_CHECK)
    _write(workdir, _GO_FILES[1], _SMOKE)


def _old_convention(workdir: Path) -> None:
    """The same files in a plain ``checks`` directory, which no longer marks them."""
    _write(workdir, "main.go", _MAIN_FIXED)
    _write(workdir, "checks/bounded_memory_test.go", _GO_CHECK)


def _rust_check(workdir: Path) -> None:
    """The wasmi shape, inserted before a commented quoted-key table that must survive intact."""
    _write(workdir, "crates/demo/src/lib.rs", "pub fn run() {}\npub fn coredump() {}\n")
    _write(workdir, "crates/demo/Cargo.toml", _CARGO.replace("# Runtime", _CARGO_TEST_TABLE + "# Runtime"))
    _write(workdir, _RUST_FILE, _RUST_CHECK)


def _rust_check_and_dependency(workdir: Path) -> None:
    """The same, with a product dependency added to the same manifest."""
    _rust_check(workdir)
    manifest = workdir / "crates/demo/Cargo.toml"
    manifest.write_text(manifest.read_text() + '\n[dependencies]\nleb128 = "0.2"\n')


def _task_tests(workdir: Path) -> None:
    """Tests a task asks for go where the project keeps its tests."""
    _write(workdir, "crates/demo/tests/coredump.rs", _RUST_CHECK)
    _write(workdir, "processor/processor_test.go", "package processor\n")
    _write(workdir, "tools/lh_checks/format.sh", "#!/bin/sh\nexit 0\n")


def _package_script(workdir: Path) -> None:
    _write(workdir, "main.go", _MAIN_FIXED)
    _write(workdir, "web/package.json", _PACKAGE.replace(
        '"test": "node --test"', '"test": "node --test",\n    "lh_spill": "node --test lh_checks/"'
    ))
    _write(workdir, "web/lh_checks/spill.test.js", "require('node:test');\n")


# name -> (edit, files a derived check registers)
_EXPORTS: dict[str, tuple[Callable[[Path], None], tuple[str, ...]]] = {
    "go": (_go_check, _GO_FILES),
    "go_unregistered": (_go_check, ()),
    "old_convention": (_old_convention, ()),
    "rust": (_rust_check, (_RUST_FILE,)),
    "rust_dependency": (_rust_check_and_dependency, (_RUST_FILE,)),
    "task_tests": (_task_tests, ()),
    "package_script": (_package_script, ("web/lh_checks/spill.test.js",)),
}


def _export(core: Path, destination: Path, edit: Callable[[Path], None], files: tuple[str, ...]) -> Export:
    """Seal one draft candidate with the real Core, registering its check definitions when given."""
    runtime = WorkRuntime(core, worktree_root=destination / "worktrees")
    work = runtime.create_work(request_id=destination.name, contract=_CONTRACT)
    with runtime.begin_execution(work.work_id, expected_revision=work.revision, draft=True) as handle:
        edit(handle.workdir)
        work = runtime.save_candidate(handle, summary="publication fixture")
    if files:
        work = runtime.register_checks(
            work.work_id, expected_revision=work.revision, reason="worker regression check",
            checks=[{"name": "lh-check", "command": "sh lh_checks/smoke.sh", "requirement": "spill",
                     "files": list(files)}],
        )
    receipt = runtime.export_candidate(work.candidate, destination / "export")
    selection = destination / "selection.json"
    selection.write_text(json.dumps({
        "work_id": work.work_id, "candidate": encode(work.candidate), "export": encode(receipt),
        "internal_accepted": False, "delivered": False,
    }))
    return Export(selection, work.work_id, work.candidate.tree)


@dataclass(frozen=True)
class Frozen:
    caller: Path
    core: Path
    baseline: str
    exports: dict[str, Export]


@pytest.fixture(scope="module")
def frozen(tmp_path_factory: pytest.TempPathFactory) -> Frozen:
    root = tmp_path_factory.mktemp("check-artifacts")
    caller = _caller(root)
    core = run_json.prepare_arena(caller, root / "arena")
    baseline = _git(core, "rev-parse", "HEAD^{tree}").strip()
    exports = {name: _export(core, root / name, edit, files) for name, (edit, files) in _EXPORTS.items()}
    return Frozen(caller, core, baseline, exports)


def _publish_into(frozen: Frozen, name: str, target: Path, **kwargs) -> tuple[list[str], dict]:
    exported = frozen.exports[name]
    evidence: dict = kwargs.pop("evidence", {})
    changed, verified = apply_candidate(
        exported.selection, target, frozen.core, frozen.baseline, work_id=exported.work_id, deadline=None,
        publication_evidence=evidence, **kwargs,
    )
    assert verified is None  # a partial export never reports a verified tree
    return changed, evidence


def _publish(frozen: Frozen, name: str, tmp_path: Path, **kwargs) -> tuple[Path, list[str], dict]:
    target = tmp_path / "caller"
    shutil.copytree(frozen.caller, target, symlinks=True)
    changed, evidence = _publish_into(frozen, name, target, **kwargs)
    return target, changed, evidence


def _status(caller: Path) -> list[str]:
    return sorted(_git(caller, "status", "--porcelain", "--untracked-files=all").splitlines())


def test_lh_checks_stay_in_the_candidate_but_are_not_published(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "go", tmp_path)

    assert changed == ["main.go"]
    assert (target / "main.go").read_text() == _MAIN_FIXED
    assert not (target / "lh_checks").exists()
    assert _status(target) == [" M main.go"]
    assert evidence["selected_tree"] == frozen.exports["go"].tree
    assert evidence["has_task_changes"] is True
    assert evidence["withheld_check_files"] == list(_GO_FILES)
    assert evidence["registered_check_files"] == list(_GO_FILES)
    assert evidence["restored_check_registrations"] == []
    listed = _git(frozen.core, "ls-tree", "-r", "--name-only", frozen.exports["go"].tree, "lh_checks").split()
    assert listed == list(_GO_FILES)


def test_the_withheld_check_still_registers_and_runs_on_the_candidate(frozen: Frozen, tmp_path: Path) -> None:
    exported = frozen.exports["go"]
    candidate = decode(CandidateRef, json.loads(exported.selection.read_text())["candidate"])
    checks = normalize_checks(
        frozen.core, candidate.checkpoint,
        [{"name": "smoke", "command": "sh lh_checks/smoke.sh", "requirement": "spill",
          "files": ["lh_checks/smoke.sh"]}],
        [], "regression check",
    )
    assert list(checks[0]["files"]) == ["lh_checks/smoke.sh"]
    archive = subprocess.run(
        ["git", f"--git-dir={frozen.core / '.git'}", "archive", "--format=tar", candidate.checkpoint],
        check=True, capture_output=True,
    ).stdout
    checkout = tmp_path / "checkout"
    safe = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(checkout, **safe)
    assert subprocess.run(["sh", "lh_checks/smoke.sh"], cwd=checkout).returncode == 0


def test_a_missing_core_registration_does_not_keep_lh_checks(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "go_unregistered", tmp_path)

    assert changed == ["main.go"]
    assert evidence["withheld_check_files"] == list(_GO_FILES)
    assert evidence["registered_check_files"] == []


def test_a_plain_checks_directory_is_the_projects_and_is_published(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "old_convention", tmp_path)

    assert changed == ["checks/bounded_memory_test.go", "main.go"]
    assert set(evidence) == {"selected_tree", "has_task_changes"}


def test_an_lh_cargo_test_table_goes_and_the_manifest_is_the_callers_bytes(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "rust", tmp_path)

    assert changed == ["crates/demo/src/lib.rs"]
    # The comment, the quoted-key table and libc are the caller's own bytes.
    assert (target / "crates/demo/Cargo.toml").read_text() == _CARGO
    assert not (target / "crates/demo/lh_checks").exists()
    assert evidence["withheld_check_files"] == [_RUST_FILE]
    assert evidence["restored_check_registrations"] == ["crates/demo/Cargo.toml"]


def test_a_manifest_that_also_carries_a_product_change_keeps_everything(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "rust_dependency", tmp_path)

    assert _RUST_FILE in changed
    assert (evidence["kept_check_reason"], evidence["kept_check_reference"]) == ("referenced", "crates/demo/Cargo.toml")


def test_tests_in_the_projects_own_places_are_published(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "task_tests", tmp_path)

    assert changed == ["crates/demo/tests/coredump.rs", "processor/processor_test.go", "tools/lh_checks/format.sh"]
    assert set(evidence) == {"selected_tree", "has_task_changes"}


def test_a_task_that_names_lh_checks_receives_the_directory(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "go", tmp_path, task_text="Keep the suite under lh_checks/.")

    assert changed == [*_GO_FILES, "main.go"]
    assert evidence["kept_check_reason"] == "task_names_checks"


def test_an_lh_package_script_goes_with_it(frozen: Frozen, tmp_path: Path) -> None:
    target, changed, evidence = _publish(frozen, "package_script", tmp_path)

    assert changed == ["main.go"]
    assert (target / "web/package.json").read_text() == _PACKAGE
    assert evidence["restored_check_registrations"] == ["web/package.json"]


def test_the_callers_verify_command_using_the_directory_keeps_it(frozen: Frozen, tmp_path: Path) -> None:
    _, changed, evidence = _publish(frozen, "go", tmp_path, external_commands=("pytest lh_checks/test_x.py",))

    assert "lh_checks/smoke.sh" in changed
    assert (evidence["kept_check_reason"], evidence["kept_check_reference"]) == ("referenced", "<check command>")


def _failing_binary_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    real = publication._git

    def slow(core, live, *args, **kwargs):
        if "--binary" in args and "--full-index" in args:
            raise subprocess.TimeoutExpired(["git", "diff", "--binary"], 30)
        return real(core, live, *args, **kwargs)

    monkeypatch.setattr(publication, "_git", slow)


def test_a_slow_derived_diff_publishes_the_sealed_patch_and_says_so(
    frozen: Frozen, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _failing_binary_diff(monkeypatch)

    target, changed, evidence = _publish(frozen, "go", tmp_path)

    assert changed == [*_GO_FILES, "main.go"]
    assert evidence["strip_fallback"].startswith("TimeoutExpired:")
    assert evidence["kept_check_reason"] == "strip_fallback" and evidence["kept_check_directories"] == []


def test_any_error_of_the_derivation_falls_back(frozen: Frozen, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args, **_kwargs):
        raise TypeError("unhashable type: 'list'")

    monkeypatch.setattr(check_artifacts, "_first_reference", broken)

    _, changed, evidence = _publish(frozen, "go", tmp_path)

    assert changed == [*_GO_FILES, "main.go"]
    assert evidence["strip_fallback"] == "TypeError: unhashable type: 'list'"


def test_the_publication_deadline_is_not_turned_into_a_fallback(
    frozen: Frozen, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def expired(*_args, **_kwargs):
        raise TimeoutError("candidate publication exceeded its hard deadline")

    monkeypatch.setattr(publication, "deliverable_tree", expired)

    with pytest.raises(TimeoutError):
        _publish(frozen, "go", tmp_path)


def test_every_publication_accounts_for_the_directory(
    frozen: Frozen, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "caller"
    shutil.copytree(frozen.caller, target, symlinks=True)
    with monkeypatch.context() as patched:
        _failing_binary_diff(patched)
        _, first = _publish_into(frozen, "go", target)
    # The caller now holds the full candidate; nothing is written again.
    changed, second = _publish_into(frozen, "go", target)

    assert first["kept_check_reason"] == "strip_fallback"
    assert changed == []
    assert second["kept_check_directories"] == ["lh_checks"]
    assert second["kept_check_reason"] == "caller_holds_candidate"
    assert "strip_fallback" not in second


def test_a_reused_evidence_sink_loses_the_previous_publications_diagnostics(frozen: Frozen, tmp_path: Path) -> None:
    evidence: dict = {}
    for name, root in (("rust", tmp_path / "first"), ("task_tests", tmp_path / "second")):
        target = root / "caller"
        shutil.copytree(frozen.caller, target, symlinks=True)
        _publish_into(frozen, name, target, evidence=evidence)
        if name == "rust":
            assert evidence["withheld_check_files"] == [_RUST_FILE]

    assert set(evidence) == {"selected_tree", "has_task_changes"}


def test_publishing_again_into_the_published_caller_writes_nothing(frozen: Frozen, tmp_path: Path) -> None:
    target, _, _ = _publish(frozen, "rust", tmp_path)

    changed, evidence = _publish_into(frozen, "rust", target)

    assert changed == []
    assert evidence["withheld_check_files"] == [_RUST_FILE]


def test_the_run_json_entry_reports_what_it_withheld(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    caller = _caller(tmp_path)
    seen: dict[str, str] = {}

    async def controller(options):
        exported = _export(options.workdir, options.output, _go_check, ())
        seen["selected"] = exported.tree
        return BenchmarkOutcome(
            exported.selection, False, "public_evidence_unavailable", exported.work_id, candidate_available=True
        )

    monkeypatch.setattr(cli, "run_controller", controller)
    stream = io.StringIO()
    writer = OneShotWriter(stream, request_id="check-artifacts")
    source = _run_doc(tmp_path, caller)
    result = asyncio.run(run_json.run_lh_document(str(source), [*_support(tmp_path), *_HOSTED_ARGUMENTS], writer))
    writer.write_result(result)
    records = _records(stream)
    finished = next(r["payload"] for r in records if r.get("event_type") == "lh.finished")

    assert finished["apply_error"] is None
    assert finished["applied_files"] == ["main.go"]
    assert finished["publication"]["selected_tree"] == seen["selected"]
    assert finished["publication"]["withheld_check_files"] == list(_GO_FILES)
    assert records[-1]["status"] == "completed" and records[-1]["exit_code"] == 0
    assert _status(caller) == [" M main.go"]


def _plain_repo(root: Path, baseline: dict, candidate: dict) -> tuple[Path, str, str]:
    """Two trees of one repository; a value is text, ("link", target), ("exec", text) or None."""
    repo = root / "repo"

    def put(name: str, value) -> None:
        path = repo / name
        if path.is_symlink() or path.exists():
            path.unlink()
        if value is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, tuple) and value[0] == "link":
            path.symlink_to(value[1])
        elif isinstance(value, tuple):
            path.write_text(value[1])
            path.chmod(0o755)
        else:
            path.write_text(value)

    repo.mkdir(parents=True)
    for name, value in baseline.items():
        put(name, value)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    base = _git(repo, "write-tree").strip()
    for name, value in candidate.items():
        put(name, value)
    _git(repo, "add", "-A")
    return repo, base, _git(repo, "write-tree").strip()


_PRODUCT = {"app.py": "VALUE = 1\n"}
_PRODUCT_EDIT = {"app.py": "VALUE = 2\n"}


def _derive(tmp_path: Path, baseline: dict, candidate: dict, **kwargs):
    commands = kwargs.pop("commands", ())
    repo, base, tree = _plain_repo(tmp_path, {**baseline, **_PRODUCT}, {**candidate, **_PRODUCT_EDIT})
    delivered = deliverable_tree(repo, base, tree, registration=Registration(frozenset(), commands), **kwargs)
    return repo, base, tree, delivered


def _kept(delivered, tree: str) -> tuple[str | None, str | None]:
    assert delivered.tree == tree and delivered.withheld == ()
    return delivered.kept_reason, delivered.kept_reference


def test_a_business_file_moved_into_lh_checks_keeps_it(tmp_path: Path) -> None:
    body = "".join(f"def lint_{index}():\n    return {index}\n" for index in range(20))
    _, _, tree, delivered = _derive(
        tmp_path, {"lint.py": body}, {"lint.py": None, "lh_checks/lint.py": body, "lh_checks/test_lint.py": ""},
    )
    assert _kept(delivered, tree) == ("moved_from_baseline", None)


def test_a_go_embed_of_the_directory_keeps_it(tmp_path: Path) -> None:
    _, _, tree, delivered = _derive(
        tmp_path, {"main.go": "package main\n"},
        {
            "main.go": 'package main\n\nimport "embed"\n\n//go:embed lh_checks\nvar rules embed.FS\n',
            "lh_checks/rules.json": "{}\n", "lh_checks/rules_test.go": "package checks\n",
        },
    )
    assert _kept(delivered, tree) == ("referenced", "main.go")


def test_a_go_submodule_import_keeps_the_directory(tmp_path: Path) -> None:
    _, _, tree, delivered = _derive(
        tmp_path, {"service/go.mod": "module example.com/svc\n\ngo 1.21\n", "service/main.go": "package main\n"},
        {
            "service/main.go": 'package main\n\nimport _ "example.com/svc/lh_checks"\n',
            "service/lh_checks/checks.go": "package checks\n",
        },
    )
    assert _kept(delivered, tree) == ("referenced", "service/main.go")


@pytest.mark.parametrize(
    ("baseline", "candidate", "reference"),
    [
        ({"tox.ini": "[tox]\n"}, {"tox.ini": "[tox]\ncommands = pytest lh_checks\n", "lh_checks/test_x.py": ""},
         "tox.ini"),
        ({"Makefile": "test:\n\t$(MAKE) -C lh_checks\n"}, {"lh_checks/Makefile": "all:\n"}, "Makefile"),
        ({"pkg/__init__.py": ""}, {"pkg/__init__.py": "from .lh_checks import run\n", "pkg/lh_checks/__init__.py": ""},
         "pkg/__init__.py"),
        ({"src/lib.rs": "pub fn a() {}\n"}, {"src/lib.rs": "pub mod lh_checks;\n", "src/lh_checks/mod.rs": ""},
         "src/lib.rs"),
        ({"CMakeLists.txt": "project(demo)\n"},
         {"CMakeLists.txt": "project(demo)\nadd_subdirectory(lh_checks)\n", "lh_checks/CMakeLists.txt": ""},
         "CMakeLists.txt"),
        ({"real/a.txt": "a\n", "alias": ("link", "real")},
         {"real/lh_checks/run.sh": "exit 0\n", "bin/run": ("link", "../alias/lh_checks/run.sh")}, "bin/run"),
    ],
    ids=["pytest-lh-checks", "baseline-make", "relative-import", "rust-mod", "cmake", "alias-symlink"],
)
def test_any_reference_keeps_the_directory(tmp_path: Path, baseline: dict, candidate: dict, reference: str) -> None:
    _, _, tree, delivered = _derive(tmp_path, baseline, candidate)
    assert _kept(delivered, tree) == ("referenced", reference)


def test_a_cargo_target_name_used_by_a_build_script_keeps_it(tmp_path: Path) -> None:
    cargo = '[package]\nname = "demo"\n'
    _, _, tree, delivered = _derive(
        tmp_path, {"Cargo.toml": cargo, "Makefile": "test:\n\tcargo test\n"},
        {
            "Cargo.toml": cargo + '\n[[test]]\nname = "lh_smoke"\npath = "lh_checks/smoke.rs"\n',
            "Makefile": "test:\n\tcargo test\n\tcargo test --test lh_smoke\n",
            "lh_checks/smoke.rs": "#[test]\nfn s() {}\n",
        },
    )
    assert _kept(delivered, tree) == ("referenced", "Makefile")


def test_a_package_script_name_used_elsewhere_keeps_it(tmp_path: Path) -> None:
    _, _, tree, delivered = _derive(
        tmp_path, {"package.json": _PACKAGE, "ci.yml": "steps:\n  - run: npm test\n"},
        {
            "package.json": _PACKAGE.replace(
                '"test": "node --test"', '"test": "node --test",\n    "lh_smoke": "node --test lh_checks/"'
            ),
            "ci.yml": "steps:\n  - run: npm test\n  - run: npm run lh_smoke\n",
            "lh_checks/smoke.test.js": "",
        },
    )
    assert _kept(delivered, tree) == ("referenced", "ci.yml")


def test_a_script_of_another_package_is_never_removed_and_keeps_the_directory(tmp_path: Path) -> None:
    # Any delivered text that still names lh_checks keeps the new directory,
    # even when it means another package's own (unusual) lh_checks.
    web = _PACKAGE.replace('"test": "node --test"', '"test": "node --test",\n    "lint:lh_checks": "node --test lh_checks/"')
    _, _, tree, delivered = _derive(
        tmp_path, {"web/package.json": _PACKAGE, "web/lh_checks/existing.test.js": ""},
        {"web/package.json": web, "api/lh_checks/x.test.js": ""},
    )
    assert _kept(delivered, tree) == ("referenced", "web/package.json")


_SMOKE_CARGO = '[package]\nname = "demo"\n'


@pytest.mark.parametrize(
    ("label", "baseline", "candidate", "reference"),
    [
        (
            "npm_prefix",
            {"web/package.json": _PACKAGE, "Makefile": "test:\n\tnpm --prefix web test\n", "src.js": "1\n"},
            {
                "web/package.json": _PACKAGE.replace(
                    '"test": "node --test"', '"test": "node --test",\n    "lh_spill": "node --test lh_checks/spill.test.js"'
                ),
                "Makefile": "test:\n\tnpm --prefix web test\n\tnpm --prefix web run lh_spill\n",
                "web/lh_checks/spill.test.js": "",
                "src.js": "2\n",
            },
            "Makefile",
        ),
        (
            "quoted_cargo_test",
            {"Cargo.toml": _SMOKE_CARGO, "Makefile": "test:\n\tcargo test\n", "src.rs": "1\n"},
            {
                "Cargo.toml": _SMOKE_CARGO + '\n[[test]]\nname = "lh_smoke"\npath = "lh_checks/smoke.rs"\n',
                "Makefile": 'test:\n\tcargo test\n\tcargo test --test "lh_smoke"\n',
                "lh_checks/smoke.rs": "#[test]\nfn s() {}\n",
                "src.rs": "2\n",
            },
            "Makefile",
        ),
        (
            "dotted_module",
            {"Makefile": "test:\n\tpython -m unittest\n", "app.py": "1\n"},
            {
                "Makefile": "test:\n\tpython -m unittest\n\tpython -m unittest lh_checks.test_overflow\n",
                "lh_checks/__init__.py": "",
                "lh_checks/test_overflow.py": "import unittest\n",
                "app.py": "2\n",
            },
            "Makefile",
        ),
        (
            "cd_on_its_own_line",
            {"app.py": "1\n"},
            {
                "verify.sh": "set -e\ncd lh_checks\npython -m unittest discover\n",
                "lh_checks/test_x.py": "import unittest\n",
                "app.py": "2\n",
            },
            "verify.sh",
        ),
    ],
)
def test_a_delivered_file_naming_the_directory_or_its_targets_in_any_spelling_keeps_it(
    tmp_path: Path, label: str, baseline: dict, candidate: dict, reference: str
) -> None:
    _, _, tree, delivered = _derive(tmp_path, baseline, candidate)
    assert _kept(delivered, tree) == ("referenced", reference), label


def test_a_manifest_that_is_not_the_baseline_byte_for_byte_keeps_everything(tmp_path: Path) -> None:
    base = '{\n  "config": {\n    "flag": 0\n  },\n  "scripts": {\n    "test": "x"\n  }\n}\n'
    candidate = base.replace('"flag": 0', '"flag": false').replace(
        '"test": "x"', '"test": "x",\n    "lh_x": "node --test lh_checks/"'
    )
    _, _, tree, delivered = _derive(
        tmp_path / "json", {"package.json": base}, {"package.json": candidate, "lh_checks/t.test.js": ""},
    )
    assert _kept(delivered, tree) == ("referenced", "package.json")

    cargo = '[package]\nname = "demo"\n'
    for case, table in (
        ("array-name", '[[test]]\nname = ["lh_x"]\npath = "lh_checks/x.rs"\n'),
        ("no-prefix", '[[test]]\nname = "coredump"\npath = "lh_checks/x.rs"\n'),
    ):
        _, _, tree, delivered = _derive(
            tmp_path / case, {"Cargo.toml": cargo}, {"Cargo.toml": cargo + "\n" + table, "lh_checks/x.rs": ""},
        )
        assert _kept(delivered, tree) == ("referenced", "Cargo.toml")

    existing = cargo + 'autotests = false\n\n[[test]]\nname = "lh_e"\npath = "tests/e.rs"\n'
    _, _, tree, delivered = _derive(
        tmp_path / "modified", {"Cargo.toml": existing, "tests/e.rs": ""},
        {"Cargo.toml": existing.replace("tests/e.rs", "lh_checks/e.rs"), "lh_checks/e.rs": ""},
    )
    assert _kept(delivered, tree) == ("referenced", "Cargo.toml")


def test_a_directory_with_its_own_module_manifest_is_kept(tmp_path: Path) -> None:
    work = "go 1.21\n\nuse .\n"
    _, _, tree, delivered = _derive(
        tmp_path, {"go.work": work, "go.mod": "module example.com/demo\n", "main.go": "package main\n"},
        {
            "go.work": work + "use ./lh_checks\n",
            "main.go": 'package main\n\nimport _ "example.com/lh_suite/helpers"\n',
            "lh_checks/go.mod": "module example.com/lh_suite\n",
            "lh_checks/helpers/helpers.go": "package helpers\n",
        },
    )
    assert _kept(delivered, tree) == ("module_manifest_in_directory", "lh_checks/go.mod")


def test_a_subpackage_import_of_the_directory_keeps_it(tmp_path: Path) -> None:
    _, _, tree, delivered = _derive(
        tmp_path, {"go.mod": "module example.com/demo\n", "main.go": "package main\n"},
        {"main.go": 'package main\n\nimport _ "example.com/demo/lh_checks/helpers"\n',
         "lh_checks/helpers/helpers.go": "package helpers\n"},
    )
    assert _kept(delivered, tree) == ("referenced", "main.go")


def test_a_cli_entry_of_another_object_is_never_taken_for_a_script(tmp_path: Path) -> None:
    base = '{\n  "name": "demo",\n  "bin": {\n    "demo": "./demo.js"\n  },\n  "scripts": {\n    "test": "x"\n  }\n}\n'
    candidate = base.replace('"demo": "./demo.js"', '"demo": "./demo.js",\n    "lh_cli": "./lh-cli.js"')
    repo, _, _, delivered = _derive(
        tmp_path, {"package.json": base},
        {"package.json": candidate, "lh-cli.js": "#!/usr/bin/env node\n", "lh_checks/smoke.js": ""},
    )
    assert delivered.withheld == ("lh_checks/smoke.js",) and delivered.restored == ()
    assert _git(repo, "show", f"{delivered.tree}:package.json") == candidate


@pytest.mark.parametrize(
    "command",
    ['cargo test --test "lh_smoke"', "npm --prefix web run lh_spill", "python -m lh_checks.smoke"],
)
def test_any_lh_name_in_a_command_that_is_not_the_controllers_keeps_it(tmp_path: Path, command: str) -> None:
    _, _, tree, delivered = _derive(tmp_path, {}, {"lh_checks/smoke.py": ""}, commands=(command,))
    assert _kept(delivered, tree) == ("referenced", "<check command>")


def test_a_file_the_task_asks_to_deliver_is_kept_wherever_it_was_put(tmp_path: Path) -> None:
    _, _, tree, delivered = _derive(
        tmp_path, {}, {"lh_checks/test_overflow.py": "def test_overflow(): pass\n"},
        task_text="修复溢出并随补丁提交 test_overflow.py。",
    )
    assert _kept(delivered, tree) == ("task_names_file", "lh_checks/test_overflow.py")


def test_a_link_that_passes_through_the_directory_keeps_it(tmp_path: Path) -> None:
    _, _, tree, delivered = _derive(
        tmp_path, {"program": "#!/bin/sh\n"},
        {"run": ("link", "lh_checks/../program"), "lh_checks/smoke.sh": ""},
    )
    assert _kept(delivered, tree) == ("referenced", "run")


def test_documentation_that_runs_the_directory_keeps_it(tmp_path: Path) -> None:
    _, _, tree, delivered = _derive(
        tmp_path, {"README.rst": "Demo\n"},
        {"README.rst": "Demo\n\n>>> from lh_checks import smoke\n", "lh_checks/smoke.py": ""},
        commands=("python -m doctest README.rst",),
    )
    assert _kept(delivered, tree) == ("referenced", "README.rst")


def test_a_mode_change_of_a_manifest_is_published_as_it_is(tmp_path: Path) -> None:
    cargo = '[package]\nname = "demo"\n'
    table = '\n[[test]]\nname = "lh_x"\npath = "lh_checks/x.rs"\n'
    for case, candidate, restored in (
        ("mode-only", ("exec", cargo), ()),
        ("table-and-mode", ("exec", cargo + table), ("Cargo.toml",)),
    ):
        repo, _, _, delivered = _derive(
            tmp_path / case, {"Cargo.toml": cargo}, {"Cargo.toml": candidate, "lh_checks/x.rs": ""},
        )
        assert delivered.withheld == ("lh_checks/x.rs",) and delivered.restored == restored
        entry = _git(repo, "ls-tree", delivered.tree, "Cargo.toml").split()
        assert entry[0] == "100755" and _git(repo, "show", f"{delivered.tree}:Cargo.toml") == cargo


@pytest.mark.parametrize(
    "task",
    ["请在lh_checks/目录新增测试", "Put the new suite in ./lh_checks", "Tests live in .\\lh_checks\\spill",
     "在 lh_checks 目录"],
)
def test_a_task_that_names_lh_checks_in_any_spelling_keeps_it(tmp_path: Path, task: str) -> None:
    _, _, tree, delivered = _derive(tmp_path, {}, {"lh_checks/test_spill.py": ""}, task_text=task)
    assert _kept(delivered, tree) == ("task_names_checks", None)


def test_a_task_naming_plain_checks_does_not_keep_lh_checks(tmp_path: Path) -> None:
    _, _, _, delivered = _derive(tmp_path, {}, {"lh_checks/test_spill.py": ""}, task_text="Add bounds checks/ here.")
    assert delivered.withheld == ("lh_checks/test_spill.py",)


def test_nothing_left_of_the_task_keeps_everything(tmp_path: Path) -> None:
    repo, base, tree = _plain_repo(tmp_path, _PRODUCT, {"lh_checks/t.py": ""})
    delivered = deliverable_tree(repo, base, tree)
    assert _kept(delivered, tree) == ("no_task_changes_left", None)
