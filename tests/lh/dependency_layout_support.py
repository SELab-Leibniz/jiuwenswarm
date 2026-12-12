# Copyright (c) 2026 Chrys. All rights reserved.

"""Self-made installed trees of the two phase-1 layouts, written the way the package managers leave them.

``build_npm_workspace`` is an npm workspace with a root install and an install
below one workspace package (the happy-dom / quill shape, rule B): two
workspace links, a nested ``x@2`` below ``packages/a``, a root ``x@1``, a
dependency of a dependency below ``helper``, a platform-optional package that is
installed and one that is not, and ``.bin`` links at three levels.

``build_pnpm_no_root`` is a pnpm 10 isolated workspace whose root tracks no
``package.json`` (the optique shape, rule D): a pure virtual store, two
importers, a ``link:`` workspace dependency, a store dependency link, one
private hoisted link and a pnpm ``.bin`` shim.

Nothing is downloaded; only the standard library is used.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT_PACKAGE = {
    "name": "monorepo",
    "private": True,
    "workspaces": ["packages/a", "packages/b"],
    "devDependencies": {"runner": "^3.0.0"},
}
PACKAGE_A = {
    "name": "@demo/a",
    "version": "1.0.0",
    "dependencies": {"x": "^2.0.0", "@demo/b": "^1.0.0"},
    "devDependencies": {"tool": "^2.0.0"},
}
PACKAGE_B = {
    "name": "@demo/b",
    "version": "1.2.0",
    "dependencies": {"x": "^1.0.0", "helper": "^1.0.0", "tool": "^1.0.0"},
}
# Location -> lock entry of every installed package (links and source entries are added below).
INSTALLED = {
    "node_modules/x": {"version": "1.4.0", "resolved": "https://registry.example.invalid/x-1.4.0.tgz"},
    "node_modules/helper": {
        "version": "1.0.0",
        "dependencies": {"runner": "^1.0.0"},
        "optionalDependencies": {"@esbuild/darwin-arm64": "0.1.0", "@esbuild/linux-x64": "0.1.0"},
    },
    "node_modules/helper/node_modules/runner": {"version": "1.0.0", "bin": {"runner": "bin/run.js"}},
    "node_modules/runner": {"version": "3.1.0", "dev": True, "bin": {"runner": "bin/run.js"}},
    "node_modules/tool": {"version": "1.1.0", "bin": {"tool": "cli.js"}},
    "node_modules/@esbuild/linux-x64": {"version": "0.1.0", "optional": True, "os": ["linux"], "cpu": ["x64"]},
    "packages/a/node_modules/x": {"version": "2.1.0"},
    "packages/a/node_modules/tool": {"version": "2.0.0", "dev": True, "bin": {"tool": "cli.js"}},
}
NOT_INSTALLED = {
    "node_modules/@esbuild/darwin-arm64": {"version": "0.1.0", "optional": True, "os": ["darwin"], "cpu": ["arm64"]},
}
BIN_LINKS = {
    "node_modules/.bin/runner": "../runner/bin/run.js",
    "node_modules/.bin/tool": "../tool/cli.js",
    "node_modules/helper/node_modules/.bin/runner": "../runner/bin/run.js",
    "packages/a/node_modules/.bin/tool": "../tool/cli.js",
}


def jtext(value: object) -> str:
    return json.dumps(value, indent=2) + "\n"


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=Layout", "-c", "user.email=layout@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    return done.stdout


def write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)


def link(path: Path, target: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)


def npm_lock() -> dict:
    packages: dict[str, dict] = {
        "": {key: value for key, value in ROOT_PACKAGE.items() if key != "private"},
        "packages/a": dict(PACKAGE_A),
        "packages/b": dict(PACKAGE_B),
        "node_modules/@demo/a": {"resolved": "packages/a", "link": True},
        "node_modules/@demo/b": {"resolved": "packages/b", "link": True},
    }
    packages.update(INSTALLED)
    packages.update(NOT_INSTALLED)
    return {"name": "monorepo", "lockfileVersion": 3, "requires": True, "packages": packages}


def commit(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    for name, text in files.items():
        write(repo / name, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "baseline")


def install_package(repo: Path, location: str, entry: dict) -> None:
    name = location.rsplit("node_modules/", 1)[-1]
    manifest = {"name": name, "version": entry["version"]}
    if "bin" in entry:
        manifest["bin"] = entry["bin"]
    write(repo / location / "package.json", jtext(manifest))
    write(repo / location / "index.js", f"module.exports = {json.dumps(name + '@' + entry['version'])};\n")
    for path in (entry.get("bin") or {}).values():
        write(repo / location / path, "#!/usr/bin/env node\nconsole.log('" + name + "');\n", 0o755)


def install_record(repo: Path) -> None:
    lock = npm_lock()["packages"]
    record = {key: value for key, value in lock.items() if key and key not in NOT_INSTALLED}
    write(repo / "node_modules/.package-lock.json", jtext({"name": "monorepo", "lockfileVersion": 3, "packages": record}))


def build_npm_workspace(repo: Path) -> Path:
    """The committed workspace and its ignored install, as ``npm ci`` leaves it."""
    commit(
        repo,
        {
            ".gitignore": "node_modules/\n",
            "package.json": jtext(ROOT_PACKAGE),
            "package-lock.json": jtext(npm_lock()),
            "packages/a/package.json": jtext(PACKAGE_A),
            "packages/a/index.js": "module.exports = require('x');\n",
            "packages/b/package.json": jtext(PACKAGE_B),
            "packages/b/index.js": "module.exports = require('x');\n",
        },
    )
    for location, entry in INSTALLED.items():
        install_package(repo, location, entry)
    link(repo / "node_modules/@demo/a", "../../packages/a")
    link(repo / "node_modules/@demo/b", "../../packages/b")
    for path, target in BIN_LINKS.items():
        link(repo / path, target)
    install_record(repo)
    return repo


# -- pnpm 10, no root package.json ------------------------------------------------------------

PNPM_LOCK = """lockfileVersion: '9.0'

settings:
  autoInstallPeers: true
  excludeLinksFromLockfile: false

importers:

  packages/cli:
    dependencies:
      '@demo/core':
        specifier: 'workspace:'
        version: link:../core
      tiny:
        specifier: ^1.0.0
        version: 1.2.0
    devDependencies:
      tsx:
        specifier: ^4.0.0
        version: 4.1.0

  packages/core:
    dependencies:
      tiny:
        specifier: ^1.0.0
        version: 1.2.0

packages:

  esbuild-lite@0.2.0:
    resolution: {integrity: sha512-ZXNidWlsZC1saXRl}

  tiny@1.2.0:
    resolution: {integrity: sha512-dGlueQ==}

  tsx@4.1.0:
    resolution: {integrity: sha512-dHN4}
    hasBin: true

snapshots:

  esbuild-lite@0.2.0: {}

  tiny@1.2.0: {}

  tsx@4.1.0:
    dependencies:
      esbuild-lite: 0.2.0
"""
MODULES_YAML = """hoistPattern:
  - '*'
hoistedDependencies:
  esbuild-lite@0.2.0:
    esbuild-lite: private
included:
  dependencies: true
  devDependencies: true
  optionalDependencies: true
layoutVersion: 5
nodeLinker: isolated
packageManager: pnpm@10.26.1
pendingBuilds: []
publicHoistPattern: []
registries:
  default: https://registry.example.invalid/
skipped: []
storeDir: /tmp/pnpm-store/v10
virtualStoreDir: .pnpm
virtualStoreDirMaxLength: 120
"""
CORE = {"name": "@demo/core", "version": "0.1.0", "dependencies": {"tiny": "^1.0.0"}}
CLI = {
    "name": "@demo/cli",
    "version": "0.1.0",
    "dependencies": {"@demo/core": "workspace:", "tiny": "^1.0.0"},
    "devDependencies": {"tsx": "^4.0.0"},
}
STORE = "node_modules/.pnpm"


def pnpm_shim(target: str, node_path: list[str] | None = None) -> str:
    """What pnpm 10.26.1 writes for a ``.bin`` entry that runs ``node <target>`` (real bytes, optique image)."""
    text = (
        "#!/bin/sh\n"
        'basedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")\n'
        "\n"
        "case `uname` in\n"
        "    *CYGWIN*|*MINGW*|*MSYS*)\n"
        "        if command -v cygpath > /dev/null 2>&1; then\n"
        '            basedir=`cygpath -w "$basedir"`\n'
        "        fi\n"
        "    ;;\n"
        "esac\n"
        "\n"
    )
    if node_path is not None:
        joined = ":".join(node_path)
        text += (
            'if [ -z "$NODE_PATH" ]; then\n'
            f'  export NODE_PATH="{joined}"\n'
            "else\n"
            f'  export NODE_PATH="{joined}:$NODE_PATH"\n'
            "fi\n"
        )
    return text + (
        'if [ -x "$basedir/node" ]; then\n'
        f'  exec "$basedir/node"  "$basedir/{target}" "$@"\n'
        "else\n"
        f'  exec node  "$basedir/{target}" "$@"\n'
        "fi\n"
    )


def store_package(repo: Path, name: str, version: str, *, bins: dict[str, str] | None = None) -> str:
    location = f"{STORE}/{name.replace('/', '+')}@{version}/node_modules/{name}"
    manifest: dict[str, object] = {"name": name, "version": version}
    if bins:
        manifest["bin"] = bins
    write(repo / location / "package.json", jtext(manifest))
    write(repo / location / "index.js", "module.exports = 1;\n")
    for path in (bins or {}).values():
        write(repo / location / path, "#!/usr/bin/env node\n", 0o644)
    return location


def build_pnpm_no_root(repo: Path) -> Path:
    """The committed pnpm workspace without a root manifest, and its ignored install."""
    commit(
        repo,
        {
            ".gitignore": "node_modules/\n",
            "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
            "pnpm-lock.yaml": PNPM_LOCK,
            "packages/core/package.json": jtext(CORE),
            "packages/core/index.js": "module.exports = require('tiny');\n",
            "packages/cli/package.json": jtext(CLI),
            "packages/cli/index.js": "module.exports = require('@demo/core');\n",
        },
    )
    write(repo / "node_modules/.modules.yaml", MODULES_YAML)
    write(repo / "node_modules/.pnpm-workspace-state-v1.json", "{}\n")
    write(repo / STORE / "lock.yaml", PNPM_LOCK)
    store_package(repo, "tiny", "1.2.0")
    store_package(repo, "tsx", "4.1.0", bins={"tsx": "dist/cli.mjs"})
    store_package(repo, "esbuild-lite", "0.2.0")
    link(repo / STORE / "tsx@4.1.0/node_modules/esbuild-lite", "../../esbuild-lite@0.2.0/node_modules/esbuild-lite")
    link(repo / STORE / "node_modules/esbuild-lite", "../esbuild-lite@0.2.0/node_modules/esbuild-lite")
    link(repo / "packages/core/node_modules/tiny", "../../../node_modules/.pnpm/tiny@1.2.0/node_modules/tiny")
    link(repo / "packages/cli/node_modules/tiny", "../../../node_modules/.pnpm/tiny@1.2.0/node_modules/tiny")
    link(repo / "packages/cli/node_modules/tsx", "../../../node_modules/.pnpm/tsx@4.1.0/node_modules/tsx")
    link(repo / "packages/cli/node_modules/@demo/core", "../../../core")
    write(repo / "packages/cli/node_modules/.bin/tsx", pnpm_shim("../tsx/dist/cli.mjs"), 0o755)
    return repo
