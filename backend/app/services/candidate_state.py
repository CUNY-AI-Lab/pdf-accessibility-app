"""Candidate evidence and decisions; release predicates are unchanged.

Candidate: inputs -> tagged -> validated -> assessing -> assessed -> published.
Known self-replays are allowed.
Selection: accepted iff compliant and nonregressing; otherwise rejected. Check
verdicts pass/fail/warning/skip/error may be reassessed into any known verdict.
Release/hold remains in release_policy.py.
"""

from enum import StrEnum

from app.services.job_transitions import guard_transition


class CandidatePhase(StrEnum):
    INPUTS = "inputs"
    TAGGED = "tagged"
    VALIDATED = "validated"
    ASSESSING = "assessing"
    ASSESSED = "assessed"
    PUBLISHED = "published"


CANDIDATE_TRANSITIONS = {
    CandidatePhase.INPUTS: {CandidatePhase.TAGGED},
    CandidatePhase.TAGGED: {CandidatePhase.VALIDATED},
    CandidatePhase.VALIDATED: {CandidatePhase.ASSESSING},
    CandidatePhase.ASSESSING: {CandidatePhase.ASSESSED},
    CandidatePhase.ASSESSED: {CandidatePhase.PUBLISHED},
    CandidatePhase.PUBLISHED: set(),
}


def candidate_phase(current: CandidatePhase, phase: CandidatePhase) -> CandidatePhase:
    guard_transition(current, phase, CANDIDATE_TRANSITIONS, entity="candidate")
    return phase


def advance_candidate(candidate, phase: CandidatePhase):
    candidate.phase = candidate_phase(candidate.phase, phase)


class CandidateDecision(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


def candidate_decision(*, compliant: bool, nonregressing: bool) -> CandidateDecision:
    return (
        CandidateDecision.ACCEPTED
        if compliant and nonregressing
        else CandidateDecision.REJECTED
    )


class CheckVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    WARNING = "warning"
    SKIP = "skip"
    ERROR = "error"


CHECK_TRANSITIONS = {state: set(CheckVerdict) for state in CheckVerdict}


def set_check_verdict(check, verdict):
    guard_transition(check.get("status", verdict), verdict, CHECK_TRANSITIONS, entity="check")
    check["status"] = verdict
