"""Mainnet-fork proof that the callback row sees every live handler.

Not part of the default unit run. From the repo root, with an archive Ethereum
RPC in the environment (never commit the URL):

    RUN_FORK_TESTS=1 ETH_RPC_URL=<mainnet archive RPC> \
        .venv/bin/python -m pytest fork_tests/test_callback_handlers_fork.py -q

The fork is the shared anvil fixture in fork_tests/conftest.py, pinned to a
FusionFactory v11 block. Nothing is broadcast to mainnet.

The row used to read only the `(sender, selector)` keys the strategy named, so
a second `updateCallbackHandler` (here, the Aave pool's `executeOperation`)
still produced "all 1 callback handlers registered". The live map is rebuilt
from `CallbackHandlerUpdated`: a later update overwrites, a zero handler
removes, and an extra, missing, or mismatched entry fails by name.

`since_block=None` binary-searches for the first block with code. The second
test mines the clone, the OWNER grant, and the first handler into that one
block, so a search that starts one block later drops both events.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from web3 import Web3

from deploy.callbacks import selector
from deploy.config import StrategyConfig
from deploy.context import load_context
from deploy.verification import verify
from fork_tests.conftest import ANVIL_KEY, WETH, AnvilFork
from ipor_fusion.config.roles import Roles
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.fusion_factory import FusionFactory

# Anvil's documented default account #0. The key is the public test key.
DEPLOYER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
ZERO = "0x" + "00" * 20
MORPHO_SIG = "onMorphoFlashLoan(uint256,bytes)"
# Aave V3 Pool flash-loan callback. The review repro registered this sender
# and selector beside the declared Morpho handler.
AAVE_SIG = "executeOperation(address,uint256,uint256,address,bytes)"
UPDATE = "updateCallbackHandler(address,address,bytes4)"


def _calldata(signature: str, types: list[str], values: list) -> bytes:
    from eth_abi import encode
    from eth_utils import function_signature_to_4byte_selector

    return function_signature_to_4byte_selector(signature) + encode(types, values)


def _send(w3, sender: str, to: str, data: bytes, gas: int = 4_000_000):
    tx = w3.eth.send_transaction({
        "from": Web3.to_checksum_address(sender),
        "to": Web3.to_checksum_address(to),
        "data": data,
        "gas": gas,
    })
    receipt = w3.eth.wait_for_transaction_receipt(tx, timeout=120)
    if receipt.status != 1:
        raise RuntimeError(f"reverted {tx.hex()} from {sender} to {to}")
    return receipt


def _register(w3, vault: str, handler: str, sender: str, signature: str):
    _send(w3, DEPLOYER, vault, _calldata(
        UPDATE, ["address", "address", "bytes4"],
        [Web3.to_checksum_address(handler), Web3.to_checksum_address(sender), selector(signature)],
    ))


def _cfg(handlers: list[dict]) -> StrategyConfig:
    return StrategyConfig(raw={
        "vault": {"underlying": WETH},
        "fuses": [],
        "balance_fuses": [],
        "roles": {"grants": []},
        "price_feeds": [],
        "substrates": [],
        "dependency_graph": [],
        "withdraw_manager": {"window_seconds": 0},
        "callback_handlers": handlers,
    }, path=Path("callback-handlers.json"))


def _report_text(report: dict) -> str:
    return "\n".join(f"  [{bucket}] {msg}" for bucket in ("ok", "warn", "fail") for msg in report[bucket])


def _rows(report: dict, bucket: str, needle: str) -> list[str]:
    return [msg for msg in report[bucket] if needle.lower() in msg.lower()]


def _require(report: dict, bucket: str, needle: str, what: str) -> None:
    if not _rows(report, bucket, needle):
        raise AssertionError(f"{what}: expected {needle!r} in {bucket}\n{_report_text(report)}")


def _forbid(report: dict, bucket: str, needle: str, what: str) -> None:
    hit = _rows(report, bucket, needle)
    if hit:
        raise AssertionError(f"{what}: did not expect {needle!r} in {bucket}: {hit}\n{_report_text(report)}")


def test_callback_row_fails_extra_missing_and_mismatched_handlers(mainnet_fork: AnvilFork):
    w3 = Web3(Web3.HTTPProvider(mainnet_fork.url, request_kwargs={"timeout": 60}))
    ctx = Web3Context.from_url(mainnet_fork.url, private_key=ANVIL_KEY)
    deploy_ctx = load_context("mainnet-ethereum-fusion")
    factory = FusionFactory(deploy_ctx.fusion_factory)
    receipt = factory.clone(
        asset_name="Callback Rows",
        asset_symbol="cROWS",
        underlying_token=Web3.to_checksum_address(WETH),
        redemption_delay_seconds=1,
        owner=Web3.to_checksum_address(DEPLOYER),
        dao_fee_package_index=0,
    ).send(ctx)
    instance = factory.decode_clone_receipt(receipt)
    vault = instance.plasma_vault
    since = int(receipt.blockNumber)
    print(f"cloned {vault} at block {since}", flush=True)

    # OWNER admins ATOMIST; ATOMIST admins FUSE_MANAGER, which may call updateCallbackHandler.
    _send(w3, DEPLOYER, instance.access_manager, _calldata(
        "grantRole(uint64,address,uint32)", ["uint64", "address", "uint32"],
        [int(Roles.ATOMIST_ROLE), DEPLOYER, 0],
    ))
    _send(w3, DEPLOYER, instance.access_manager, _calldata(
        "grantRole(uint64,address,uint32)", ["uint64", "address", "uint32"],
        [int(Roles.FUSE_MANAGER_ROLE), DEPLOYER, 0],
    ))

    morpho = deploy_ctx.resolve_address("morpho_blue")
    aave = deploy_ctx.resolve_address("aave_v3_pool")
    morpho_handler = deploy_ctx.callback_handler("CallbackHandlerMorpho")
    euler_handler = deploy_ctx.callback_handler("CallbackHandlerEuler")
    declared = [{
        "handler": "CallbackHandlerMorpho",
        "sender": "morpho_blue",
        "signature": MORPHO_SIG,
    }]
    cfg = _cfg(declared)
    session = SimpleNamespace(ctx=ctx, signer=DEPLOYER)
    instance_dict = {
        "plasma_vault": vault,
        "access_manager": instance.access_manager,
        "withdraw_manager": instance.withdraw_manager,
        "fee_manager": instance.fee_manager,
        "rewards_manager": instance.rewards_manager,
        "price_manager": instance.price_manager,
        "context_manager": instance.context_manager,
        "initial_owner": instance.initial_owner,
    }

    def run():
        return verify(cfg, deploy_ctx, session, instance_dict, since_block=since, deployer=DEPLOYER)

    def snap() -> str:
        return w3.provider.make_request("evm_snapshot", [])["result"]

    def revert(snapshot_id: str) -> None:
        ok = w3.provider.make_request("evm_revert", [snapshot_id])["result"]
        if not ok:
            raise RuntimeError(f"evm_revert rejected {snapshot_id}")

    base = snap()

    _register(w3, vault, morpho_handler, morpho, MORPHO_SIG)
    clean = run()
    print("declared only:\n" + _report_text(clean), flush=True)
    _require(clean, "ok", "callback handlers registered", "declared handler is the whole map")
    _forbid(clean, "fail", "callback handler", "a matching map is not a callback failure")

    _register(w3, vault, morpho_handler, aave, AAVE_SIG)
    extra = run()
    print("extra aave handler:\n" + _report_text(extra), flush=True)
    _require(extra, "fail", "extra callback handler", "an undeclared handler fails the row")
    _require(extra, "fail", aave, "the extra failure names the Aave pool sender")
    _require(extra, "fail", "0x" + selector(AAVE_SIG).hex(), "the extra failure names the executeOperation selector")
    _forbid(extra, "ok", "callback handlers registered", "an extra handler is not reported as all registered")
    _forbid(extra, "fail", "missing callback handler", "the declared Morpho handler is still present")

    # evm_revert consumes the snapshot, so each branch needs a fresh one.
    revert(base)
    base = snap()
    missing = run()
    print("nothing registered:\n" + _report_text(missing), flush=True)
    _require(missing, "fail", "missing callback handler", "a declared handler with no event fails")
    _require(missing, "fail", MORPHO_SIG, "the missing failure names the declared signature")
    _require(missing, "fail", morpho, "the missing failure names the Morpho sender")

    _register(w3, vault, morpho_handler, morpho, MORPHO_SIG)
    _register(w3, vault, ZERO, morpho, MORPHO_SIG)
    removed = run()
    print("declared then removed:\n" + _report_text(removed), flush=True)
    _require(removed, "fail", "missing callback handler", "a later zero handler removes the entry")
    _forbid(removed, "ok", "callback handlers registered", "a removed handler is not still registered")

    revert(base)
    base = snap()
    _register(w3, vault, euler_handler, morpho, MORPHO_SIG)
    mismatched = run()
    print("wrong handler:\n" + _report_text(mismatched), flush=True)
    _require(mismatched, "fail", "mismatched callback handler", "the wrong handler for a declared key fails")
    _require(mismatched, "fail", euler_handler, "the mismatch names the on-chain handler")
    _require(mismatched, "fail", morpho_handler, "the mismatch names the declared handler")
    _forbid(mismatched, "fail", "missing callback handler", "a present wrong handler is a mismatch, not a gap")

    _register(w3, vault, morpho_handler, morpho, MORPHO_SIG)
    updated = run()
    print("later update to the declared handler:\n" + _report_text(updated), flush=True)
    _require(updated, "ok", "callback handlers registered", "a later update overwrites the wrong handler")
    _forbid(updated, "fail", "callback handler", "the latest handler is the one that counts")

    revert(base)
    _register(w3, vault, morpho_handler, morpho, MORPHO_SIG)
    _register(w3, vault, morpho_handler, aave, AAVE_SIG)
    _register(w3, vault, ZERO, aave, AAVE_SIG)
    cleared = run()
    print("extra then removed:\n" + _report_text(cleared), flush=True)
    _require(cleared, "ok", "callback handlers registered", "removing the extra leaves the declared map")
    _forbid(cleared, "fail", "extra callback handler", "a zero handler drops the extra entry")
    _forbid(cleared, "fail", "callback handler", "the cleared map matches the strategy")


def _queue(w3, sender: str, to: str, data: bytes, nonce: int, gas: int):
    return w3.eth.send_transaction({
        "from": Web3.to_checksum_address(sender),
        "to": Web3.to_checksum_address(to),
        "data": data,
        "gas": gas,
        "nonce": nonce,
    })


def _automine(w3, enabled: bool) -> None:
    res = w3.provider.make_request("anvil_setAutomine", [enabled])
    if res.get("error"):
        raise RuntimeError(f"anvil_setAutomine {enabled} rejected: {res['error']}")


def test_unknown_since_block_includes_the_clone_block(mainnet_fork: AnvilFork):
    """A late bisection drops the clone block's first role and callback events."""
    w3 = Web3(Web3.HTTPProvider(mainnet_fork.url, request_kwargs={"timeout": 60}))
    ctx = Web3Context.from_url(mainnet_fork.url, private_key=ANVIL_KEY)
    deploy_ctx = load_context("mainnet-ethereum-fusion")
    factory = FusionFactory(deploy_ctx.fusion_factory)
    clone = factory.clone(
        asset_name="Birth Block",
        asset_symbol="bROWS",
        underlying_token=Web3.to_checksum_address(WETH),
        redemption_delay_seconds=1,
        owner=Web3.to_checksum_address(DEPLOYER),
        dao_fee_package_index=0,
    )
    preview = clone.call(ctx)
    morpho = deploy_ctx.resolve_address("morpho_blue")
    morpho_handler = deploy_ctx.callback_handler("CallbackHandlerMorpho")
    nonce = w3.eth.get_transaction_count(DEPLOYER)
    grant = "grantRole(uint64,address,uint32)"

    _automine(w3, False)
    try:
        clone_hash = _queue(w3, DEPLOYER, clone.to, clone.data, nonce, 20_000_000)
        _queue(w3, DEPLOYER, preview.access_manager, _calldata(
            grant, ["uint64", "address", "uint32"],
            [int(Roles.ATOMIST_ROLE), DEPLOYER, 0],
        ), nonce + 1, 1_000_000)
        _queue(w3, DEPLOYER, preview.access_manager, _calldata(
            grant, ["uint64", "address", "uint32"],
            [int(Roles.FUSE_MANAGER_ROLE), DEPLOYER, 0],
        ), nonce + 2, 1_000_000)
        update_hash = _queue(w3, DEPLOYER, preview.plasma_vault, _calldata(
            UPDATE, ["address", "address", "bytes4"],
            [morpho_handler, morpho, selector(MORPHO_SIG)],
        ), nonce + 3, 1_000_000)
        mined = w3.provider.make_request("evm_mine", [])
        if mined.get("error"):
            raise RuntimeError(f"evm_mine rejected: {mined['error']}")
    finally:
        _automine(w3, True)

    clone_receipt = w3.eth.wait_for_transaction_receipt(clone_hash, timeout=60)
    update_receipt = w3.eth.wait_for_transaction_receipt(update_hash, timeout=60)
    if clone_receipt.status != 1 or update_receipt.status != 1:
        raise RuntimeError(
            f"birth-block txs reverted: clone={clone_receipt.status} update={update_receipt.status}"
        )
    instance = factory.decode_clone_receipt(clone_receipt)
    if instance.plasma_vault != preview.plasma_vault:
        raise RuntimeError(
            f"preview vault {preview.plasma_vault} != mined vault {instance.plasma_vault}"
        )
    birth = int(clone_receipt.blockNumber)
    if int(update_receipt.blockNumber) != birth:
        raise RuntimeError(
            f"handler update mined in {int(update_receipt.blockNumber)}, clone in {birth}"
        )
    if w3.eth.get_code(instance.plasma_vault, birth - 1):
        raise RuntimeError(f"vault already had code at block {birth - 1}")
    if not w3.eth.get_code(instance.plasma_vault, birth):
        raise RuntimeError(f"vault has no code at its clone block {birth}")

    cfg = _cfg([{
        "handler": "CallbackHandlerMorpho",
        "sender": "morpho_blue",
        "signature": MORPHO_SIG,
    }])
    session = SimpleNamespace(ctx=ctx, signer=DEPLOYER)
    instance_dict = {
        "plasma_vault": instance.plasma_vault,
        "access_manager": instance.access_manager,
        "withdraw_manager": instance.withdraw_manager,
        "fee_manager": instance.fee_manager,
        "rewards_manager": instance.rewards_manager,
        "price_manager": instance.price_manager,
        "context_manager": instance.context_manager,
        "initial_owner": instance.initial_owner,
    }
    report = verify(cfg, deploy_ctx, session, instance_dict, since_block=None, deployer=DEPLOYER)
    print(f"birth block {birth}:\n" + _report_text(report), flush=True)
    _require(report, "ok", "callback handlers registered", "the birth-block handler is in the scan")
    _forbid(report, "fail", "missing callback handler", "bisection must not start after the clone block")
    _require(report, "fail", "still holds OWNER", "the clone-block RoleGranted is in the scan")

