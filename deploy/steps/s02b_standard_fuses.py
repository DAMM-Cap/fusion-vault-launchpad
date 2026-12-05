"""Step 02b: upgrade factory-injected standard fuses to the latest version.

The FusionFactory injects a standard fuse set at clone (e.g. BurnRequestFeeFuse).
That set can lag the whitelist: on 2026-09-01 a vault was cloned with
BurnRequestFeeFuse V1 (0x79e8…) while V2 (0x6Deb…) was already the latest, and
had to be swapped by hand. The deploy context lists ``standard_fuses`` oldest →
newest; this step adds the newest and removes any older ones present.
"""
from __future__ import annotations

from ipor_fusion.core.plasma_vault import PlasmaVault

from deploy.fuses import plan_standard_fuse_upgrade

NAME = "02b_standard_fuses"


def _factory_injected(session, deploy_ctx) -> set[str]:
    """The standard fuse a fresh clone carries: FusionFactory.getBurnRequestFeeFuseAddress()."""
    from eth_utils import function_signature_to_4byte_selector
    w3 = session.ctx.web3
    try:
        ret = w3.eth.call({"to": deploy_ctx.fusion_factory,
                           "data": function_signature_to_4byte_selector("getBurnRequestFeeFuseAddress()")})
        return {w3.to_checksum_address(ret[-20:])}
    except Exception:
        return set()


def run(cfg, deploy_ctx, session, instance, state, broadcast):
    if state.has_step(NAME):
        print(f"[{NAME}] already done — skipping")
        return
    standard = [str(a) for a in deploy_ctx.standard_fuses()]
    vault = PlasmaVault(instance["plasma_vault"])
    try:
        on_chain = {str(a) for a in vault.get_fuses().call(session.ctx)}
    except Exception as ex:  # dry-run against a not-yet-deployed preview address
        on_chain = _factory_injected(session, deploy_ctx)
        print(f"[{NAME}] vault not deployed yet (dry-run) — assuming the factory-injected standard fuses {sorted(on_chain)}")
    to_add, to_remove = plan_standard_fuse_upgrade(on_chain, standard)
    if not to_add and not to_remove:
        print(f"[{NAME}] standard fuses already at latest ({standard[-1] if standard else 'none'})")
        state.record(NAME)
        return
    print(f"[{NAME}] upgrade standard fuses: add={to_add} remove={to_remove}")
    rec = session.recorder.add(
        # key on the added fuse only: a dry-run cannot see which old fuse the factory injects
        NAME, action="upgradeStandardFuses", key=",".join(to_add),
        target=instance["plasma_vault"], function="addFuses(address[]) / removeFuses(address[])",
        args={"add": to_add, "remove": to_remove},
    )
    if not broadcast:
        return
    txs = []
    if to_add:
        r = vault.add_fuses([session.ctx.web3.to_checksum_address(a) for a in to_add]).send(session.ctx)
        txs.append(r["transactionHash"].hex()); print(f"[{NAME}] addFuses tx {txs[-1]}")
    if to_remove:
        r = vault.remove_fuses([session.ctx.web3.to_checksum_address(a) for a in to_remove]).send(session.ctx)
        txs.append(r["transactionHash"].hex()); print(f"[{NAME}] removeFuses tx {txs[-1]}")
    rec.executed = True
    rec.tx_hash = txs[-1] if txs else None
    state.record(NAME, tx_hashes=txs)
