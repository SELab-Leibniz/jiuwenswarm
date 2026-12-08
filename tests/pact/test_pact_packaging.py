# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The reviewer's data files must survive an installed, non-editable build.

Every test here would have passed before and failed on the real deployment: the
suite ran from a source checkout, where ``templates/`` is simply on disk, while
the evaluation platform installs a wheel. ``pyproject.toml`` declares package
data as an explicit allowlist, so a new non-Python directory is dropped unless
it is named, and the package still imports cleanly. The first review is then the
only thing that fails.
"""
from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path
import tomllib

import pytest

from jiuwenswarm.pact import rlar, rlar_upstream
from jiuwenswarm.pact.config import ConfigError, RunConfig
from jiuwenswarm.pact.loop import require_reviewer_templates
from jiuwenswarm.pact.rlar import RLAR_REVIEWER_MODE, RLAR_UPSTREAM_MODE

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "jiuwenswarm"


def declared_patterns() -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = data["tool"]["setuptools"]["package-data"]
    return list(package_data.get("jiuwenswarm", [])) + list(package_data.get("*", []))


def _is_module(path: Path) -> bool:
    """A file ships as a module only inside a real package, all the way up."""
    if path.suffix != ".py":
        return False
    for parent in path.parents:
        if parent == PACKAGE:
            return True
        if not (parent / "__init__.py").exists():
            return False
    return False


def data_files() -> list[Path]:
    """Every file under jiuwenswarm/pact that a build would not ship as a module.

    ``templates/`` has no ``__init__.py``, so everything in it is data, including
    the verbatim upstream ``rlar-init.py``, which is a reference copy rather than
    an importable module.
    """
    return sorted(path for path in (PACKAGE / "pact").rglob("*")
                  if path.is_file() and not _is_module(path)
                  and "__pycache__" not in path.parts)


def test_the_package_actually_has_data_files_to_protect():
    # Guards the test itself: an empty sweep would make the next test vacuous.
    found = data_files()
    assert len(found) >= 8, found
    assert any(path.name == "rlar-init.py" for path in found), "a .py data file must be swept too"


@pytest.mark.parametrize("relative", [str(path.relative_to(PACKAGE)) for path in data_files()])
def test_every_pact_data_file_is_declared_as_package_data(relative):
    patterns = declared_patterns()
    assert any(fnmatch(relative, pattern) or fnmatch(Path(relative).name, pattern)
               for pattern in patterns), (
        f"{relative} would be dropped from an installed build; add it to "
        f"[tool.setuptools.package-data] in pyproject.toml")


@pytest.mark.parametrize("mode, directory", [
    (RLAR_UPSTREAM_MODE, rlar_upstream.TEMPLATE_DIR),
    (RLAR_REVIEWER_MODE, rlar.TEMPLATE_DIR),
])
def test_each_rlar_mode_finds_its_templates_on_disk(mode, directory):
    assert (directory / "prompt-texts.json").is_file()
    assert (directory / "review-notes.SKILL.md").is_file()
    require_reviewer_templates(RunConfig(reviewer_mode=mode))


def test_missing_templates_are_refused_before_a_worker_round(monkeypatch, tmp_path):
    """A deployment without the data files must fail immediately, not mid-review."""
    monkeypatch.setattr(rlar_upstream, "TEMPLATE_DIR", tmp_path / "absent")
    with pytest.raises(ConfigError, match="package data"):
        require_reviewer_templates(RunConfig(reviewer_mode=RLAR_UPSTREAM_MODE))


def test_the_legacy_mode_needs_no_data_files(monkeypatch, tmp_path):
    """``--pact`` must keep working even where the RLAR templates are absent."""
    monkeypatch.setattr(rlar_upstream, "TEMPLATE_DIR", tmp_path / "absent")
    monkeypatch.setattr(rlar, "TEMPLATE_DIR", tmp_path / "absent")
    require_reviewer_templates(RunConfig())
