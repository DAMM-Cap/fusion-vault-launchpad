"""Step 13: Mode A handoff. One AccessManager multicall, or nothing.

Floors, final grants and the deployer's renounce go out together. A revert
rolls all three back, so a failed handoff leaves the deployer holding every
role it held before the transaction. ``OWNER_ROLE`` is renounced last.

Not Mode A: this step records nothing and sends nothing. Supervised clones
stay on the manual renounce in ``docs/10-hardening.md``.

The calldata is built by ``deploy.handoff``, which does not import the SDK.
This module resolves role ids and reads ``hasRole``; it does not encode.
"""
from __future__ import annotations

from web3 import Web3

from deploy.handoff import (
    HandoffRefused,
    OWNER_ROLE_NAME,
    PUBLIC_ROLE_NAME,
    build_handoff,
    handoff_problems,
    mode_a,
    predicted_held_roles,
)
from deploy.role_helpers import has_role_raw

NAME = "13_mode_a_handoff"


def _role_table() -> dict[str, int]:
    from ipor_fusion.config.roles import Roles

    return {role.name: int(role.value) for role in Roles if role.name != PUBLIC_ROLE_NAME}


def _held(web3, am_address: str, account: str, role_ids: dict[str, int]) -> list[tuple[str, int]]:
    return [
        (name, role_id)
        for name, role_id in role_ids.items()
        if has_role_raw(web3, am_address, role_id, account)
    ]


def _print_plan(plan) -> None:
    print(f"[{NAME}] one AccessManager multicall, {len(plan.inner)} inner calls, OWNER last:")
    for index, call in enumerate(plan.inner, 1):
        print(f"[{NAME}]   {index}. {call.kind:<8} {call.key} {call.args}")


def run(cfg, deploy_ctx, session, instance, state, broadcast):
    if state.has_step(NAME):
        print(f"[{NAME}] already done — skipping")
        return
    if not mode_a(cfg.raw):
        print(f"[{NAME}] not Mode A (deployer_temporary_owner is not true) — skipping")
        return

    # Refuse before any chain read and before any send. A missing owner grant
    # must not clone, configure, or hand off.
    deployer = Web3.to_checksum_address(session.signer)
    problems = handoff_problems(cfg.raw, deployer)
    if problems:
        raise HandoffRefused(problems)

    if not instance or not instance.get("plasma_vault") or not instance.get("access_manager"):
        raise RuntimeError(f"[{NAME}] needs a cloned vault (plasma_vault and access_manager in state)")
    vault = Web3.to_checksum_address(instance["plasma_vault"])
    am_address = Web3.to_checksum_address(instance["access_manager"])
    role_ids = _role_table()

    if broadcast:
        held = _held(session.ctx.web3, am_address, deployer, role_ids)
        if not held:
            print(f"[{NAME}] deployer {deployer} holds no role — nothing to hand off")
            state.record(NAME, tx_hashes=[], notes={"noop": "deployer holds no role"})
            return
    else:
        held = [(name, role_ids[name]) for name in predicted_held_roles(cfg.raw, deployer)]

    plan = build_handoff(
        cfg.raw,
        deployer=deployer,
        vault=vault,
        held_roles=held,
        role_ids=role_ids,
    )
    _print_plan(plan)
    rec = session.recorder.add(
        NAME,
        action="handoff",
        key="mode-a",
        target=am_address,
        function="multicall(bytes[])",
        args=plan.identity_args(),
        note="floors, then final grants, then renounceRole for every role the deployer holds, OWNER last",
    )
    if not broadcast:
        return

    receipt = session.ctx.send(am_address, plan.calldata)
    tx_hash = receipt["transactionHash"].hex()
    rec.executed = True
    rec.tx_hash = tx_hash
    rec.gas_used = int(receipt["gasUsed"])
    print(f"[{NAME}] tx {tx_hash} gas={rec.gas_used}")
    state.record(
        NAME,
        tx_hashes=[tx_hash],
        notes={
            "renounced": [name for name, _role_id in held],
            "owner_last": held_has_owner_last(plan),
        },
    )


def held_has_owner_last(plan) -> bool:
    renounces = [call.key for call in plan.inner if call.kind == "renounce"]
    return not renounces or renounces[-1] == OWNER_ROLE_NAME
