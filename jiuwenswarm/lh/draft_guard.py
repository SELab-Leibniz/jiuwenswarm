"""Compare frozen generated checks on P0 and a later, unaccepted draft."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from jiuwenswarm.pact_core.runtime.types import CandidateRef, VerificationEvidence, WorkSnapshot

from .checkpoint_guard import sha256_file
from .verification_diagnosis import evidence, result_for

Method = tuple[str, str, str]


def _digest(proof: VerificationEvidence) -> str | None:
    try:
        if proof.artifact.is_file() and not proof.artifact.is_symlink():
            return sha256_file(proof.artifact)
    except OSError:
        pass
    return None


def _outcomes(proof: VerificationEvidence) -> dict[Method, str]:
    """Only completed, attributed assertions can independently win or lose a vote."""
    rows: dict[Method, str] = {}
    names: set[str] = set()
    for row in proof.check_results:
        name, fingerprint, command = (row.get(key) for key in ("name", "fingerprint", "command"))
        if not all(isinstance(value, str) and value for value in (name, fingerprint, command)):
            return {}
        if name in names or not name.startswith("suite-") or row.get("source") != "derived":
            return {}
        names.add(name)
        status = row.get("status")
        code = row.get("exit_code")
        if type(code) is not int or status != ("passed" if code == 0 else "failed"):
            return {}
        verdict = result_for(row, command)
        if verdict == "failed":
            facts = evidence(row, command)
            if not (facts.get("assertion_executed") or facts.get("tests_failed")):
                verdict = "unknown"
        rows[name, fingerprint, command] = verdict
    return rows


@dataclass
class DraftGuard:
    """A sealed prior observation. It never grants acceptance or a host receipt."""

    proof: VerificationEvidence
    digest: str | None
    revision: int
    outcomes: dict[Method, str]
    latest: tuple[VerificationEvidence, str] | None = None

    def observe(self, state: WorkSnapshot) -> None:
        """Remember the exact last measurement across Core check disposition updates."""
        proof = state.verification
        self.latest = None
        if proof is not None and proof.candidate == state.candidate and state.contract_revision == self.revision:
            digest = _digest(proof)
            if digest is not None:
                self.latest = (proof, digest)

    def at_export(self, state: WorkSnapshot) -> dict[str, Any]:
        """Never transfer a result to a different checkpoint or changed method."""
        current = None
        if self.latest is not None and self.revision == state.contract_revision:
            saved, digest = self.latest
            if (saved.candidate == state.candidate and _digest(saved) == digest
                    and (state.verification is None or state.verification == saved)):
                current = saved
        active = {(row["name"], row["fingerprint"], row["command"]) for row in state.checks
                  if row["disposition"] in ("pending", "admitted")}
        if active != self.outcomes.keys() or len(active) != len(state.checks):
            current = None
        return self.compare(current, state.candidate)

    @classmethod
    def capture(cls, proof: VerificationEvidence, revision: int) -> DraftGuard:
        digest = _digest(proof)
        return cls(proof, digest, revision, _outcomes(proof) if digest else {})

    @property
    def green(self) -> bool:
        return self.proof.status == "passed" and set(self.outcomes.values()) == {"passed"}

    def compare(self, current: VerificationEvidence | None, candidate: CandidateRef) -> dict[str, Any]:
        before = self.proof.candidate
        result = {
            "p0_tree": before.tree,
            "candidate_tree": candidate.tree,
            "lost": [],
            "gained": [],
            "reason": "not_comparable",
        }
        if current is None or current.candidate != candidate or candidate.work_id != before.work_id:
            return result
        if candidate.tree == before.tree:
            return {**result, "reason": "same_tree"}
        if current.status not in ("passed", "failed") or self.proof.status not in ("passed", "failed"):
            return result
        if self.digest is None or _digest(self.proof) != self.digest:
            return result
        later = _outcomes(current)
        if not later or later.keys() != self.outcomes.keys():
            return result
        lost, gained = [], []
        for method, old in self.outcomes.items():
            new = later[method]
            if old not in {"passed", "failed"} or new not in {"passed", "failed"}:
                return result
            if new != old:
                (gained if new == "passed" else lost).append(method[0])
        return {**result, "lost": lost, "gained": gained,
                "reason": "strict_regression" if lost and not gained and current.status == "failed" else "no_dominance"}

    def summary(self) -> dict[str, list[str]]:
        return {
            kind: [key[0] for key, outcome in self.outcomes.items() if outcome == kind]
            for kind in ("passed", "failed", "environment", "unknown", "not_run")
        }
