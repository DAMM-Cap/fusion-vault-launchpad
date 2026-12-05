"""Mode A handoff: one AccessManager multicall, planned without a chain.

When ``vault.deployer_temporary_owner`` is true the deployer is a temporary
owner. The last transaction of the run must hand the vault over atomically,
or not at all:

1. ``execute(vault, setMinimalExecutionDelaysForRoles(...))`` — the floors.
   The setter on the access manager is restricted to ``TECH_PLASMA_VAULT_ROLE``
   (the vault). The owner-facing entry point is
   ``PlasmaVaultGovernance.setMinimalExecutionDelaysForRoles``, restricted to
   ``OWNER_ROLE`` (IPOR-Labs/ipor-fusion@aadc776,
   ``contracts/vaults/PlasmaVaultGovernance.sol``, read 2026-12-05). Calling it
   through ``AccessManager.execute`` inside this multicall keeps the deployer
   as ``msg.sender``: OpenZeppelin ``multicall`` delegatecalls
   (openzeppelin-contracts@v5.0.2 ``contracts/utils/Multicall.sol``), and
   ``execute`` authorises the original caller, then the vault.
2. ``grantRole`` for every final grant, with its execution delay. Floors are
   checked only at grant time (``IporFusionAccessManager._grantRoleInternal``),
   so they precede the grants. ``WHITELIST_ROLE`` stays in step 10.
3. ``renounceRole(uint64,address)`` for every role the deployer holds,
   ``OWNER_ROLE`` last (selector ``0xfe0776f5``,
   openzeppelin-contracts@v5.0.2 ``AccessManager.renounceRole``). The
   confirmation address is the deployer, which delegatecall preserves as
   ``msg.sender``.

A missing owner grant, a floor the grants cannot meet, or an appointed owner
who is the deployer is a refusal: nothing is encoded, and the step sends
nothing. The function is pure; the step decides whether the deployer still
holds a role.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector, to_checksum_address

from deploy.role_plan import bootstrap_roles

# Selectors cited above. Pinned so a signature drift fails the unit suite
# rather than a broadcast.
EXECUTE_SELECTOR = function_signature_to_4byte_selector("execute(address,bytes)")
MULTICALL_SELECTOR = function_signature_to_4byte_selector("multicall(bytes[])")
GRANT_ROLE_SELECTOR = function_signature_to_4byte_selector("grantRole(uint64,address,uint32)")
RENOUNCE_ROLE_SELECTOR = function_signature_to_4byte_selector("renounceRole(uint64,address)")
SET_FLOORS_SELECTOR = function_signature_to_4byte_selector(
    "setMinimalExecutionDelaysForRoles(uint64[],uint256[])"
)

# hasRole(PUBLIC_ROLE) is true for every account, and renounceRole reverts on it.
PUBLIC_ROLE_NAME = "PUBLIC_ROLE"
OWNER_ROLE_NAME = "OWNER_ROLE"
GUARDIAN_ROLE_NAME = "GUARDIAN_ROLE"
# Granted by step 10 from whitelist.initial_accounts, not by this handoff.
SKIP_GRANT_ROLES = frozenset({"WHITELIST_ROLE"})

UINT32_MAX = 2**32 - 1


class HandoffRefused(RuntimeError):
    """The handoff must not be sent. ``problems`` is the list of reasons."""

    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)
        super().__init__("Mode A handoff refused: " + "; ".join(self.problems))


@dataclass(frozen=True, slots=True)
class HandoffInner:
    """One delegatecall payload inside the handoff multicall."""

    kind: str  # "floors" | "grant" | "renounce"
    key: str
    function: str
    args: dict[str, Any]
    payload: bytes


@dataclass(frozen=True, slots=True)
class HandoffPlan:
    inner: tuple[HandoffInner, ...]
    calldata: bytes

    def identity_args(self) -> dict[str, Any]:
        """Config-determined description of the multicall. No vault address and
        no calldata: those are results, and a dry-run preview must diff clean
        against the broadcast."""
        return {
            "calls": [
                {"kind": c.kind, "key": c.key, "function": c.function, "args": c.args}
                for c in self.inner
            ]
        }


def mode_a(raw: Mapping[str, Any]) -> bool:
    return bool((raw.get("vault") or {}).get("deployer_temporary_owner"))


def assign_alpha_problems(raw: Mapping[str, Any]) -> list[str]:
    """Why ``--assign-alpha`` must not run. Empty means Mode B, where it still works.

    The handoff renounces ATOMIST, which admins ALPHA. A later deployer-signed
    grant therefore reverts. Keeping ATOMIST so that grant can succeed would
    leave the deployer in control, which is the opposite of the handoff. Alpha
    grants belong in ``roles.grants`` at handoff time. A late alpha is granted
    by the new ATOMIST holder, not the deployer.
    """
    if not mode_a(raw):
        return []
    return [
        "Mode A does not support --assign-alpha: the handoff renounces ATOMIST_ROLE, "
        "which admins ALPHA_ROLE, so a later deployer-signed grant reverts. "
        "Put the alpha grants in roles.grants so the handoff grants them while the "
        "deployer still holds ATOMIST. A late alpha is granted by the new ATOMIST holder, not the deployer."
    ]


def appointed_owner(raw: Mapping[str, Any]) -> str | None:
    """The final owner named in the strategy, or None when it is not set."""
    override = (raw.get("vault") or {}).get("initial_owner_override")
    if not override:
        return None
    return to_checksum_address(override)


def _checksum(addr: str) -> str:
    return to_checksum_address(addr)


def grant_delay(grant: Mapping[str, Any], default_delay: int) -> int:
    """Per-grant delay, or the strategy default. ``0`` is a real delay, not "unset"."""
    value = grant.get("execution_delay_seconds")
    if value is None:
        return int(default_delay)
    return int(value)


def _floors(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    return list((raw.get("roles") or {}).get("minimal_execution_delays") or [])


def _grants(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    return list((raw.get("roles") or {}).get("grants") or [])


def handoff_problems(raw: Mapping[str, Any], deployer: str | None = None) -> list[str]:
    """Why this strategy must not hand off. Empty means the plan can be built.

    ``deployer`` is omitted at load time (the signer is not known yet). The
    step and the pre-step check pass it, so a handoff that would renounce the
    only owner, or that would grant a role this step sends to the deployer, is
    refused before a transaction. ``WHITELIST_ROLE`` is not one of those
    grants: step 10 grants it and this step renounces it. A non-zero GUARDIAN
    floor or grant delay is refused even at load: it bricks the emergency pause.
    """
    problems: list[str] = []
    if not mode_a(raw):
        return problems

    owner = None
    override = (raw.get("vault") or {}).get("initial_owner_override")
    if not override:
        problems.append(
            "vault.initial_owner_override is required in Mode A: it is the account "
            "the handoff grants OWNER_ROLE before the deployer renounces"
        )
    else:
        try:
            owner = _checksum(override)
        except ValueError:
            problems.append(f"vault.initial_owner_override is not an address: {override!r}")
        else:
            if deployer is not None and owner == _checksum(deployer):
                problems.append(
                    f"appointed owner {owner} is the deployer; renouncing would leave the vault with no owner"
                )
            owner_grants = [
                g for g in _grants(raw)
                if g.get("role") == OWNER_ROLE_NAME and _same_account(g.get("account"), owner)
            ]
            if not owner_grants:
                problems.append(
                    f"appointed owner {owner} has no OWNER_ROLE grant in roles.grants; "
                    "refusing before any transaction"
                )

    default_delay = int((raw.get("roles") or {}).get("execution_delay_seconds") or 0)
    floor_for: dict[str, int] = {}
    for i, floor in enumerate(_floors(raw)):
        role = floor.get("role")
        delay = floor.get("delay_seconds")
        if not isinstance(role, str) or not role:
            problems.append(f"roles.minimal_execution_delays[{i}] has no role")
            continue
        if role in floor_for:
            problems.append(f"roles.minimal_execution_delays lists {role} more than once")
            continue
        if isinstance(delay, bool) or not isinstance(delay, int) or delay < 0:
            problems.append(f"floor for {role} is not a non-negative integer: {delay!r}")
            continue
        if delay > UINT32_MAX:
            problems.append(
                f"floor for {role} is {delay}, above uint32 max {UINT32_MAX}; a grant cannot meet it"
            )
            continue
        if role == GUARDIAN_ROLE_NAME and delay > 0:
            problems.append(
                f"floor for GUARDIAN_ROLE is {delay}s; a non-zero guardian floor bricks the "
                "emergency pause (a delayed guardian cannot updateTargetClosed, IL-8384/8394/9658). "
                "Omit it, or set 0."
            )
        floor_for[role] = delay

    for grant in _grants(raw):
        role = grant.get("role")
        # Step 10 grants WHITELIST_ROLE and this step renounces it. A grant of
        # it to the deployer does not survive, and the signer is not known when
        # the strategy is loaded, so refusing it here rejects every example.
        if role in SKIP_GRANT_ROLES:
            continue
        if deployer is not None and _same_account(grant.get("account"), deployer):
            problems.append(
                f"grant of {role} names the deployer {_checksum(deployer)}; the handoff "
                "grants it and then renounces the deployer, and the held-roles snapshot "
                "is taken before the multicall, so this grant would survive. Name the "
                "appointed holder, not the deployer."
            )

        try:
            delay = grant_delay(grant, default_delay)
        except (TypeError, ValueError):
            problems.append(f"grant of {role} has a non-integer execution_delay_seconds")
            continue
        if delay < 0 or delay > UINT32_MAX:
            problems.append(f"grant of {role} has execution delay {delay}, which does not fit uint32")
            continue
        if role == GUARDIAN_ROLE_NAME and delay > 0:
            problems.append(
                f"grant of GUARDIAN_ROLE to {grant.get('account')} has execution delay {delay}s; "
                "a non-zero guardian delay bricks the emergency pause "
                "(a delayed guardian cannot updateTargetClosed, IL-8384/8394/9658)"
            )
        floor = floor_for.get(role)
        if floor is not None and delay < floor:
            problems.append(
                f"grant of {role} to {grant.get('account')} has execution delay {delay}s, "
                f"below the floor of {floor}s; the access manager would revert "
                "TooShortExecutionDelayForRole and the whole handoff would roll back"
            )
    return problems

def refuse_known_signer(raw: Mapping[str, Any], signer: str | None) -> str | None:
    """Signer-dependent Mode A refusals, once the session knows who will sign.

    Returns the message to exit with, or None when the pipeline may send. A
    keyless dry-run has no signer (None, or the zero address the session uses
    as a placeholder); the check skips rather than guessing who the deployer is.
    Load-time rules already ran. Call this before the first step, including
    before a batch simulation sends the clone.
    """
    if signer is None:
        return None
    text = str(signer)
    if not text.startswith("0x") or int(text, 16) == 0:
        return None
    problems = handoff_problems(raw, _checksum(text))
    if not problems:
        return None
    return "Mode A handoff refused before any transaction:\n  - " + "\n  - ".join(problems)


def _same_account(account: object, expected: str) -> bool:
    if not isinstance(account, str):
        return False
    try:
        return _checksum(account) == expected
    except ValueError:
        return False


def predicted_held_roles(raw: Mapping[str, Any], deployer: str | None) -> list[str]:
    """Roles the deployer holds at the handoff in a normal run: OWNER from the
    clone, the bootstrap roles, and WHITELIST if the deployer was whitelisted.

    The broadcast reads the chain and renounces whatever is actually held. This
    set is what a dry-run can know, and what a clean plan/run diff expects.
    """
    names = [OWNER_ROLE_NAME] + [name for name, _why in bootstrap_roles(dict(raw))]
    if deployer:
        dep = _checksum(deployer)
        accounts = (raw.get("whitelist") or {}).get("initial_accounts") or []
        if any(_same_account(a, dep) for a in accounts):
            names.append("WHITELIST_ROLE")
    return list(dict.fromkeys(names))


def _require_role_id(role: str, role_ids: Mapping[str, int]) -> int:
    if role not in role_ids:
        raise KeyError(f"no role id for {role!r}; resolve it before building the handoff")
    role_id = int(role_ids[role])
    if role_id < 0 or role_id >= 2**64:
        raise ValueError(f"role id for {role} does not fit uint64: {role_id}")
    return role_id


def encode_set_floors(role_ids: Sequence[int], delays: Sequence[int]) -> bytes:
    """Vault (and access-manager) ``setMinimalExecutionDelaysForRoles`` calldata."""
    return SET_FLOORS_SELECTOR + abi_encode(["uint64[]", "uint256[]"], [list(role_ids), list(delays)])


def encode_execute(target: str, data: bytes) -> bytes:
    """``AccessManager.execute(address,bytes)`` — how a managed call sits in a multicall."""
    return EXECUTE_SELECTOR + abi_encode(["address", "bytes"], [_checksum(target), data])


def encode_grant(role_id: int, account: str, delay: int) -> bytes:
    return GRANT_ROLE_SELECTOR + abi_encode(
        ["uint64", "address", "uint32"], [int(role_id), _checksum(account), int(delay)]
    )


def encode_renounce(role_id: int, account: str) -> bytes:
    return RENOUNCE_ROLE_SELECTOR + abi_encode(
        ["uint64", "address"], [int(role_id), _checksum(account)]
    )


def encode_multicall(payloads: Sequence[bytes]) -> bytes:
    return MULTICALL_SELECTOR + abi_encode(["bytes[]"], [list(payloads)])


def renounce_order(held: Sequence[tuple[str, int]]) -> list[tuple[str, int]]:
    """Non-owner roles by id, then OWNER. A role the deployer does not hold is absent."""
    owners = [(name, rid) for name, rid in held if name == OWNER_ROLE_NAME]
    others = sorted(
        ((name, rid) for name, rid in held if name != OWNER_ROLE_NAME),
        key=lambda item: (item[1], item[0]),
    )
    return others + owners


def build_handoff(
    raw: Mapping[str, Any],
    *,
    deployer: str,
    vault: str,
    held_roles: Sequence[tuple[str, int]],
    role_ids: Mapping[str, int],
) -> HandoffPlan:
    """The multicall the handoff sends. Raises ``HandoffRefused`` instead of
    encoding a plan that must not be broadcast.

    ``held_roles`` is what the deployer holds now (on a broadcast, read from
    the chain; on a dry-run, ``predicted_held_roles``). ``PUBLIC_ROLE`` is
    dropped: ``hasRole`` is true for everyone and ``renounceRole`` reverts.
    """
    problems = handoff_problems(raw, deployer)
    if problems:
        raise HandoffRefused(problems)
    if any(name == PUBLIC_ROLE_NAME for name, _rid in held_roles):
        raise HandoffRefused([
            "PUBLIC_ROLE cannot be renounced (hasRole is true for every account and renounceRole reverts)"
        ])

    default_delay = int((raw.get("roles") or {}).get("execution_delay_seconds") or 0)
    inner: list[HandoffInner] = []

    floors = _floors(raw)
    if floors:
        floor_ids = [_require_role_id(f["role"], role_ids) for f in floors]
        floor_delays = [int(f["delay_seconds"]) for f in floors]
        vault_call = encode_set_floors(floor_ids, floor_delays)
        inner.append(HandoffInner(
            kind="floors",
            key="minimal_execution_delays",
            function="execute(address,bytes)",
            args={
                "via": "PlasmaVault.setMinimalExecutionDelaysForRoles(uint64[],uint256[])",
                "roles": [
                    {"role": f["role"], "role_id": rid, "delay_seconds": delay}
                    for f, rid, delay in zip(floors, floor_ids, floor_delays)
                ],
            },
            payload=encode_execute(vault, vault_call),
        ))

    for grant in _grants(raw):
        role = grant["role"]
        if role in SKIP_GRANT_ROLES:
            continue
        account = _checksum(grant["account"])
        delay = grant_delay(grant, default_delay)
        role_id = _require_role_id(role, role_ids)
        inner.append(HandoffInner(
            kind="grant",
            key=f"{role}->{account}",
            function="grantRole(uint64,address,uint32)",
            args={"role": role, "role_id": role_id, "account": account, "execution_delay_seconds": delay},
            payload=encode_grant(role_id, account, delay),
        ))

    deployer_cs = _checksum(deployer)
    for name, role_id in renounce_order(held_roles):
        inner.append(HandoffInner(
            kind="renounce",
            key=name,
            function="renounceRole(uint64,address)",
            args={"role": name, "role_id": int(role_id), "account": deployer_cs},
            payload=encode_renounce(role_id, deployer_cs),
        ))


    payloads = [c.payload for c in inner]
    return HandoffPlan(inner=tuple(inner), calldata=encode_multicall(payloads))
