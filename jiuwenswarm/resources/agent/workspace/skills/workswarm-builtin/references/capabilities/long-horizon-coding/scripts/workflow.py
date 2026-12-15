"""Long Horizon Coding: built-in SwarmFlow orchestration.

This script only orchestrates. Every stage, prompt and policy lives in the
built-in ``jiuwenswarm.long_horizon`` package; the host binds a run to its
project only when this exact published script is launched (digest-checked).
"""

from swarmflow import phase

from jiuwenswarm.long_horizon.flow import lh

META = {
    "name": "long-horizon-coding",
    "description": "Long-horizon coding on the Team Code project: P0 draft on the live project, then delivery",
    "whenToUse": "The Long Horizon Coding built-in skill launches this workflow; do not call it directly",
    "phases": [
        {"title": "P0", "detail": "Freeze the starting state and write the first implementation draft"},
        {"title": "Deliver", "detail": "Report the delivered candidate, checks and open questions"},
    ],
}


async def run(args):
    state = lh.start(args)
    early = lh.early_report(state)
    if early is not None:
        return early
    try:
        phase("P0")
        s0 = await lh.freeze(state)
        p0 = await lh.implement_p0(state, s0)
        phase("Deliver")
        return await lh.deliver(state, p0)
    except lh.RECOVERABLE as exc:
        return await lh.deliver_failure(state, exc)
