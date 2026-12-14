"""Advisory launch context for hosted, generated public checks."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass

# Only publish names from this list. Never execute a discovered program, inspect
# a candidate's files, probe a service, or expose PATH entries to a model.
_TOOLS = (
    "node", "npm", "pnpm", "yarn", "bun", "deno", "tsx", "ts-node", "tsc",
    "python", "python3", "pytest", "uv", "go", "cargo", "ruby", "java", "mvn",
)
_TOOL_WORD = re.compile(r"(?<![\w./+-])(?:" + "|".join(map(re.escape, _TOOLS)) + r")(?![\w.+-])")
_SERVICE = re.compile(
    r"\b(?:localhost|127\.0\.0\.1|0\.0\.0\.0|DATABASE_URL|DB_HOST)\b|\[::1\]"
    r"|\b(?:mongodb(?:\+srv)?|postgres(?:ql)?|mysql|rediss?)://"
    r"|\b(?:create(?:Nest)?Application|createTestingModule|create_app|createServer|NestFactory\.create"
    r"|create_engine|createConnection|MongoClient|DataSource|MikroORM\.init|mongoose\.connect)\s*\(",
    re.I,
)


@dataclass(frozen=True)
class PublicCheckRuntime:
    """One PATH observation shared by generation, review and checkpoint lookup."""

    found: tuple[str, ...] | None
    partial: bool = False

    @classmethod
    def capture(cls) -> PublicCheckRuntime:
        path = os.environ.get("PATH")
        # Relative entries depend on the detached checkout's working directory.
        if os.name != "posix" or not path:
            return cls(None)
        entries = path.split(os.pathsep)
        absolute = [part for part in entries if os.path.isabs(part)]
        if not absolute:
            return cls(None)
        try:
            search = os.pathsep.join(absolute)
            found = tuple(name for name in _TOOLS if shutil.which(name, path=search))
            return cls(found, partial=len(absolute) != len(entries))
        except (OSError, ValueError):
            return cls(None)

    @property
    def missing(self) -> tuple[str, ...]:
        if self.found is None:
            return ()
        return tuple(name for name in _TOOLS if name not in self.found)

    def summary(self) -> dict:
        return {
            "path_lookup": "unknown" if self.found is None else ("partial" if self.partial else "observed"),
            "found": list(self.found or ()),
            "not_found": list(self.missing),
        }

    def guidance(self) -> str:
        visibility = "Lookup unknown."
        if self.found is not None:
            visibility = (
                f"Found: {', '.join(self.found) or 'none'}. "
                f"Not found: {', '.join(self.missing) or 'none'}."
            )
            if self.partial:
                visibility += " Only absolute entries were checked. Relative entries remain unknown."
        advice = (
            "\n\nPublic check launch PATH (advisory, selected names only). " + visibility
            + " Versions, flags, project-local tools and running services are unverified. "
            "During generation and independent review trace setup through the first behavioral assertion, "
            "including scripts and imports. Preserve explicitly required commands and runtimes. For optional "
            "tooling choose a visible runner or a supported offline project-local alternative. "
        )
        if self.found and "deno" in self.missing and "node" in self.found:
            advice += (
                "For portable TypeScript prefer the project's installed runner or compiler, or feature-check "
                "Node's TypeScript support. Resolve imports against candidate source and avoid Deno-only APIs in Node. "
            )
        return advice + (
            "Avoid assuming a database or server is listening. Trace imported fixtures, dependency injection "
            "and application startup for implicit database connections. Prefer a public "
            "in-process fixture or isolate only unrelated transport while exercising the real candidate API. "
            "Keep required provider semantics, positive and negative assertions. Never fetch dependencies, "
            "skip on setup failure or turn a failing assertion into a fallback success. If no equivalent "
            "method covers the criterion, explain what is unavailable."
        )

    def mentions(self, commands: tuple[str, ...]) -> dict:
        """Only fixed names and flags may leave the command, even when it is redacted."""
        words = {word for command in commands for word in _TOOL_WORD.findall(command)}
        return {
            "missing_tools": [name for name in self.missing if name in words],
            "possible_service": any(_SERVICE.search(command) for command in commands),
        }

    def review_hint(self, commands: tuple[str, ...]) -> str:
        """Flag mentions for the independent reviewer. A reference alone cannot prove a dependency."""
        signals = self.mentions(commands)
        absent = signals["missing_tools"]
        hints = []
        if absent:
            hints.append(
                f"Draft mentions tools missing from the checked PATH entries ({', '.join(absent)}). "
                "Check actual invocation and branch reachability. Preserve valid guarded alternatives and "
                "local launchers. Replace an optional missing dependency before freezing the check."
            )
        if signals["possible_service"]:
            hints.append(
                "Draft contains a possible service reference or application bootstrap. Inspect imported "
                "configuration and ORM startup for a live connection "
                "before assertions. Preserve literal test data and required integration behavior."
            )
        return "\n\nExecution audit: " + " ".join(hints) if hints else ""
