"""Central permission policy (section 4 matrix).

Every capability maps each role to a *scope*:

    none     - not allowed
    own      - only the caller's own records
    team     - records of users in teams the caller manages
    tenant   - the whole tenant
    all      - every tenant (super admin)
    read     - read-only on the tenant (e.g. subscription for client admin)
    suggest  - may submit a suggestion, not change
    if_allowed - allowed when the tenant setting enables it
    grant    - allowed only while a support-access grant is active (super admin)

Routes declare ``Depends(require("capability"))``; services ask
``scope_of(ctx, cap)`` to build the row filter. The matrix is unit-tested row
by row (tests/test_policy.py).
"""
from __future__ import annotations

from enum import Enum

from app.enums import Role


class Cap(str, Enum):
    own_records = "own_records"                    # own leads, calls, chats, follow-ups
    own_records_write = "own_records_write"
    others_records = "others_records"              # other users' leads / calls / recordings
    play_recordings = "play_recordings"            # play recordings, read transcripts
    delete_recording = "delete_recording"          # delete recording or chat (logged)
    manage_leads = "manage_leads"                  # import, assign, reassign
    decide_shared = "decide_shared"                # owner of a shared customer
    export = "export"
    leaderboard = "leaderboard"
    settings = "settings"                          # targets, hours, thresholds, tags, ...
    manage_users = "manage_users"                  # create users / reset passwords / deactivate
    subscription = "subscription"                  # plan, seats, status
    usage = "usage"                                # usage, cost, device fleet
    audit = "audit"
    support_content = "support_content"            # support access to tenant content


T, M, A, SA = Role.telecaller, Role.manager, Role.client_admin, Role.super_admin

MATRIX: dict[Cap, dict[Role, str]] = {
    Cap.own_records:       {T: "own", M: "team", A: "tenant", SA: "grant"},
    Cap.own_records_write: {T: "own", M: "none", A: "none", SA: "none"},
    Cap.others_records:    {T: "none", M: "team", A: "tenant", SA: "grant"},
    Cap.play_recordings:   {T: "own", M: "team", A: "tenant", SA: "grant"},
    Cap.delete_recording:  {T: "none", M: "none", A: "tenant", SA: "none"},
    Cap.manage_leads:      {T: "none", M: "team", A: "tenant", SA: "none"},
    Cap.decide_shared:     {T: "none", M: "team", A: "tenant", SA: "none"},
    Cap.export:            {T: "none", M: "team", A: "tenant", SA: "none"},
    Cap.leaderboard:       {T: "if_allowed", M: "team", A: "tenant", SA: "none"},
    Cap.settings:          {T: "none", M: "suggest", A: "tenant", SA: "all"},
    Cap.manage_users:      {T: "none", M: "none", A: "tenant", SA: "all"},
    Cap.subscription:      {T: "none", M: "none", A: "read", SA: "all"},
    Cap.usage:             {T: "own", M: "team", A: "tenant", SA: "all"},
    Cap.audit:             {T: "none", M: "none", A: "tenant", SA: "all"},
    Cap.support_content:   {T: "none", M: "none", A: "grant_giver", SA: "grant"},
}

# Read-only super-admin sub-role: tenant health only, never content.
SUPPORT_SUBROLE_ALLOWED = {Cap.usage}


def scope_for(role: Role | str, cap: Cap | str, sub_role: str | None = None) -> str:
    role = Role(role)
    cap = Cap(cap)
    if role == Role.super_admin and sub_role == "support" and cap not in SUPPORT_SUBROLE_ALLOWED:
        return "none"
    return MATRIX[cap].get(role, "none")


def allowed(role: Role | str, cap: Cap | str, sub_role: str | None = None) -> bool:
    return scope_for(role, cap, sub_role) not in {"none"}
