"""A create's first command (`"exec"` in POST /v1/sandboxes; 3 Dec 2026).

A client that creates a sandbox and then runs a command in it makes two calls; a create may carry that command
instead, and its answer carries the command's result as POST /v1/sandboxes/{id}/exec gives it. On a warm create it
runs right after its claim hands the VM over (`first_exec` of the claim, only to an agent that reports `claim_exec`),
so it costs no call of its own: inside the owner process's claim call (redu's speed plan of 4 Dec 2026, S3 M2), or,
with an owner process from before that or no exec count of the sandbox free, through the agent's exec after the claim;
on every other path the API runs it once, through the agent's exec, after the sandbox is made and before the answer. The sandbox is made and the caller's either way: a command that could
not run is answered as `{"error": {"code", "message"}}` in place of its result, never as a failed create.

A command is never run twice: when a warm claim that carried it failed (it may have run in that VM before the failure),
the create that goes on elsewhere does not run it again and answers OUTCOME_UNKNOWN.
"""

from __future__ import annotations

from typing import Any

from sandredu.common import faults

# an owner process's ShimError codes (api/app.py _remote_error) as the first command's error codes
SHIM_CODES = {"denied": "denied_by_rule", "invalid_state": "sandbox_not_running", "suspended": "sandbox_not_running",
              "saved": "sandbox_not_running", "gone": "sandbox_not_running", "not_found": "sandbox_not_running",
              "busy": "busy", "guest": "guest_error"}

OUTCOME_UNKNOWN = {"error": {"code": "outcome_unknown",
                             "message": "the first command may have started on the machine first chosen for this "
                                        "sandbox, which failed, and it is never run twice: run it again if it should "
                                        "run"}}


def error(e: BaseException) -> dict[str, dict[str, str]]:
    """The first command's error answer for an exception raised running it (here, or across RPC or the data path)."""
    name, _ = faults.remote_parts(e)
    kwargs = getattr(e, "kwargs", None)
    code = getattr(e, "code", None) or (kwargs.get("code") if isinstance(kwargs, dict) else None)
    if name == "ShimError":
        out = SHIM_CODES.get(str(code or ""), "internal")
    elif name == "TooManyRequests":
        out = "busy"
    elif name in ("GuestError", "GuestUnavailable"):
        out = "guest_error"
    else:
        out = "internal"
    return {"error": {"code": out, "message": faults.summary(e)}}


def is_error(result: Any) -> bool:
    return isinstance(result, dict) and isinstance(result.get("error"), dict)
