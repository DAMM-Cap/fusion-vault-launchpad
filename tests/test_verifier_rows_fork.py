"""Mainnet-fork proof of the check_fuses and deployer-holds-no-role rows.

Skipped unless FORK_E2E=1. CI's unit job has no SDK and no anvil, and this
module imports neither at collection time, so `pytest` stays green there.
The fork URL is ETH_RPC_URL; it is never hardcoded.

The pass case is a fork clone after a handoff: roles granted to another
account, the deployer renounced, one whitelisted fuse declared and added.
Each regression mutates that state, asserts the row's own failure message,
and reverts. Those messages are absent from a verifier without the rows, so
the same test is the fail-before proof.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("FORK_E2E") != "1",
    reason="set FORK_E2E=1 and ETH_RPC_URL to run the mainnet-fork verifier rows",
)

# Anvil's documented default accounts. The key is the public test key, already
# printed by `anvil` itself; it is not a production secret.
ANVIL_PORT = 18513
DEPLOYER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
DEPLOYER_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
APPOINTED = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
STRAY = "0x000000000000000000000000000000000000dEaD"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
DEPRECATED_BALANCE = "0x05bCb16a50DaFE0526FB7b3941B81B1B74a7877e"
ATOMIST_DELAY = 259200
CANDIDATE_FUSES = (
    "AaveV3CollateralFuse",
    "SparkLendSupplyFuse",
    "AguaSupplyFuse",
    "UniversalTokenSwapperFuse",
    "AaveV3WithPriceOracleMiddlewareBalanceFuse",
)


def _rpc() -> str:
    rpc = os.environ.get("ETH_RPC_URL")
    if not rpc:
        raise RuntimeError("FORK_E2E=1 requires ETH_RPC_URL (not hardcoded; never commit it)")
    return rpc


def _wait_anvil(port: int, proc: subprocess.Popen, log_path: Path) -> None:
    from web3 import Web3

    deadline = time.time() + 180
    url = f"http://127.0.0.1:{port}"
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"anvil exited {proc.returncode}; see {log_path}")
        try:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 2}))
            if w3.is_connected() and w3.eth.chain_id == 1:
                return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError(f"anvil did not fork mainnet within 180s; see {log_path}")


def _calldata(signature: str, types: list[str], values: list) -> bytes:
    from eth_abi import encode
    from eth_utils import function_signature_to_4byte_selector

    return function_signature_to_4byte_selector(signature) + encode(types, values)


def _send(w3, sender: str, to: str, data: bytes, gas: int = 4_000_000):
    from web3 import Web3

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


def _grant(w3, access_manager: str, sender: str, role: int, account: str, delay: int):
    _send(w3, sender, access_manager, _calldata(
        "grantRole(uint64,address,uint32)", ["uint64", "address", "uint32"], [role, account, delay],
    ))


def _renounce(w3, access_manager: str, sender: str, role: int):
    _send(w3, sender, access_manager, _calldata(
        "renounceRole(uint64,address)", ["uint64", "address"], [role, sender],
    ))


def _has_role(w3, access_manager: str, role: int, account: str) -> bool:
    from eth_abi import decode
    from web3 import Web3

    raw = w3.eth.call({
        "to": Web3.to_checksum_address(access_manager),
        "data": _calldata("hasRole(uint64,address)", ["uint64", "address"], [role, account]),
    })
    is_member, _delay = decode(["bool", "uint32"], bytes(raw))
    return bool(is_member)


def _active_fuses(w3, deploy_ctx) -> list[str]:
    """Active whitelist fuses from a short snapshot candidate list.

    A full market scan is one upstream RPC per fuse on a cold fork. The snapshot
    already names current fuse addresses; two active ones are enough to plant a
    declared fuse and an extra.
    """
    from deploy.whitelist import STATE_ACTIVE, read_fuse_statuses

    candidates = []
    for name in CANDIDATE_FUSES:
        addr = deploy_ctx.snapshot.get(name)
        if addr:
            candidates.append((name, addr))
    if len(candidates) < 2:
        raise RuntimeError(f"snapshot is missing fuse candidates: {candidates}")
    statuses = read_fuse_statuses(w3, deploy_ctx.fuse_whitelist, candidates)
    return [s.address for s in statuses if s.listed and s.state == STATE_ACTIVE]


def _report_text(report: dict) -> str:
    return "\n".join(f"  [{bucket}] {msg}" for bucket in ("ok", "warn", "fail") for msg in report[bucket])


def _assert_contains(report: dict, bucket: str, needle: str, what: str) -> None:
    if not any(needle.lower() in msg.lower() for msg in report[bucket]):
        raise AssertionError(f"{what}: expected {needle!r} in {bucket}\n{_report_text(report)}")


def _instance_fuses(ctx, vault: str) -> list[str]:
    from ipor_fusion.core.plasma_vault import PlasmaVault

    return [str(a) for a in PlasmaVault(vault).get_fuses().call(ctx)]


def test_verifier_rows_pass_after_handoff_and_fail_when_broken():
    from types import SimpleNamespace

    from web3 import Web3

    from deploy.config import StrategyConfig
    from deploy.context import load_context
    from deploy.verification import verify
    from deploy.whitelist import STATE_ACTIVE, STATE_DEPRECATED, read_fuse_statuses
    from ipor_fusion.config.roles import Roles
    from ipor_fusion.core.context import Web3Context
    from ipor_fusion.core.fusion_factory import FusionFactory

    anvil = os.environ.get("ANVIL", "anvil")
    log_path = Path("/tmp/verifier-rows-anvil.log")
    log = log_path.open("w")
    proc = subprocess.Popen(
        [anvil, "--fork-url", _rpc(), "--port", str(ANVIL_PORT)],
        stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        _wait_anvil(ANVIL_PORT, proc, log_path)
        print("anvil forked", flush=True)
        url = f"http://127.0.0.1:{ANVIL_PORT}"
        w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 60}))
        ctx = Web3Context.from_url(url, private_key=DEPLOYER_KEY)
        deploy_ctx = load_context("mainnet-ethereum-fusion")
        factory = FusionFactory(deploy_ctx.fusion_factory)
        receipt = factory.clone(
            asset_name="Verifier Rows",
            asset_symbol="vROWS",
            underlying_token=Web3.to_checksum_address(WETH),
            redemption_delay_seconds=1,
            owner=Web3.to_checksum_address(DEPLOYER),
            dao_fee_package_index=0,
        ).send(ctx)
        instance = factory.decode_clone_receipt(receipt)
        vault = instance.plasma_vault
        access_manager = instance.access_manager
        since = int(receipt.blockNumber)
        print(f"cloned {vault} at block {since}", flush=True)

        owner = int(Roles.OWNER_ROLE)
        atomist = int(Roles.ATOMIST_ROLE)
        fuse_manager = int(Roles.FUSE_MANAGER_ROLE)
        guardian = int(Roles.GUARDIAN_ROLE)
        _grant(w3, access_manager, DEPLOYER, atomist, DEPLOYER, 0)
        _grant(w3, access_manager, DEPLOYER, fuse_manager, DEPLOYER, 0)

        active = _active_fuses(w3, deploy_ctx)
        assert len(active) >= 2, f"need two active whitelist fuses, found {active}"
        probe, extra = active[0], active[1]
        print(f"probe {probe} extra {extra}", flush=True)
        deploy_ctx.set_fuse_override("ProbeSupplyFuse", probe)
        standard = {a.lower() for a in deploy_ctx.standard_fuses()}
        on_chain = [Web3.to_checksum_address(a) for a in _instance_fuses(ctx, vault)]
        statuses = {
            s.address.lower(): s
            for s in read_fuse_statuses(w3, deploy_ctx.fuse_whitelist, [(a, a) for a in on_chain])
        }
        for addr in on_chain:
            status = statuses.get(addr.lower())
            keep = (
                status is not None and status.listed and addr.lower() in standard
                and status.state in (STATE_ACTIVE, STATE_DEPRECATED)
            )
            if keep or addr.lower() == probe.lower():
                continue
            _send(w3, DEPLOYER, vault, _calldata("removeFuses(address[])", ["address[]"], [[addr]]))
        _send(w3, DEPLOYER, vault, _calldata("addFuses(address[])", ["address[]"], [[probe]]))

        _grant(w3, access_manager, DEPLOYER, owner, APPOINTED, 0)
        _grant(w3, access_manager, DEPLOYER, atomist, APPOINTED, ATOMIST_DELAY)
        _grant(w3, access_manager, DEPLOYER, fuse_manager, APPOINTED, 0)
        print("handoff grants sent", flush=True)

        cfg = StrategyConfig(raw={
            "vault": {"underlying": WETH},
            "fuses": [{"name": "ProbeSupplyFuse"}],
            "balance_fuses": [],
            "roles": {"grants": [
                {"role": "OWNER_ROLE", "account": APPOINTED, "execution_delay_seconds": 0},
                {"role": "ATOMIST_ROLE", "account": APPOINTED, "execution_delay_seconds": ATOMIST_DELAY},
                {"role": "FUSE_MANAGER_ROLE", "account": APPOINTED, "execution_delay_seconds": 0},
            ]},
            "price_feeds": [],
            "substrates": [],
            "dependency_graph": [],
            "withdraw_manager": {"window_seconds": 0},
            "callback_handlers": [],
        }, path=Path("e2e-verifier-rows.json"))
        session = SimpleNamespace(ctx=ctx, signer=DEPLOYER)
        instance_dict = {
            "plasma_vault": vault,
            "access_manager": access_manager,
            "withdraw_manager": instance.withdraw_manager,
            "fee_manager": instance.fee_manager,
            "rewards_manager": instance.rewards_manager,
            "price_manager": instance.price_manager,
            "context_manager": instance.context_manager,
            "initial_owner": instance.initial_owner,
        }

        before = verify(cfg, deploy_ctx, session, instance_dict, since_block=since)
        print("pre-renounce report:\n" + _report_text(before), flush=True)
        _assert_contains(before, "fail", "still holds", "deployer still holding a role")
        _assert_contains(before, "fail", DEPLOYER, "deployer address in the role failure")
        zero = "0x" + "00" * 20
        keyless = verify(
            cfg, deploy_ctx, SimpleNamespace(ctx=ctx, signer=zero), instance_dict,
            since_block=since, deployer=DEPLOYER,
        )
        _assert_contains(keyless, "fail", "still holds", "keyless verify uses the recorded deployer")
        _assert_contains(keyless, "fail", DEPLOYER, "recorded deployer address, not the zero signer")
        assert not any(
            zero.lower() in msg.lower() and "still holds" in msg.lower() for msg in keyless["fail"]
        ), _report_text(keyless)

        for role in (fuse_manager, atomist, owner):
            if _has_role(w3, access_manager, role, DEPLOYER):
                _renounce(w3, access_manager, DEPLOYER, role)
        for role in Roles:
            if role in (Roles.PUBLIC_ROLE, Roles.OWNER_ROLE, Roles.ATOMIST_ROLE, Roles.FUSE_MANAGER_ROLE):
                continue
            if _has_role(w3, access_manager, int(role), DEPLOYER):
                _renounce(w3, access_manager, DEPLOYER, int(role))
        print("deployer renounced", flush=True)

        passed = verify(cfg, deploy_ctx, session, instance_dict, since_block=since)
        print("post-handoff report:\n" + _report_text(passed), flush=True)
        _assert_contains(passed, "ok", "holds no role", "handoff pass: deployer row")
        _assert_contains(passed, "ok", "check_fuses:", "handoff pass: check_fuses row")
        _assert_contains(passed, "ok", f"delay={ATOMIST_DELAY}s", "execution delay enumerated from RoleGranted")
        _assert_contains(passed, "ok", APPOINTED, "appointed holder enumerated")
        assert not any("still holds" in msg for msg in passed["fail"]), _report_text(passed)

        def snap() -> str:
            return w3.provider.make_request("evm_snapshot", [])["result"]

        def revert(snapshot_id: str) -> None:
            ok = w3.provider.make_request("evm_revert", [snapshot_id])["result"]
            if not ok:
                raise RuntimeError(f"evm_revert rejected {snapshot_id}")
        # These two must fail on a head that warns on every deprecated standard
        # fuse, and that calls the factory balance fuse a pending upgrade.
        proof_gaps = []
        factory_balance = Web3.to_checksum_address(
            deploy_ctx.snapshot.require("BalanceFuseBurnRequestFee", "factory balance fuse")
        )
        factory_warned = any(
            factory_balance.lower() in msg.lower()
            and "no whitelist entry" in msg.lower()
            and "not cleared by any step" in msg.lower()
            for msg in passed["warn"]
        )
        factory_failed = any(factory_balance.lower() in msg.lower() for msg in passed["fail"])
        if not factory_warned or factory_failed:
            proof_gaps.append(
                "factory no-entry balance fuse must warn (not fail) and name the reason\n"
                + _report_text(passed)
            )

        deprecated = Web3.to_checksum_address(
            deploy_ctx.snapshot.require("BurnRequestFeeFuse", "deprecated standard fuse")
        )
        dep_status = read_fuse_statuses(
            w3, deploy_ctx.fuse_whitelist, [("BurnRequestFeeFuse", deprecated)],
        )[0]
        if dep_status.state != STATE_DEPRECATED or not dep_status.listed:
            raise RuntimeError(
                f"BurnRequestFeeFuse {deprecated} is not a listed deprecated fuse: {dep_status}"
            )
        deploy_ctx.set_fuse_override("DeprecatedFeeFuse", deprecated)
        deprecated_cfg = StrategyConfig(raw={
            **cfg.raw,
            "fuses": [*cfg.raw["fuses"], {"name": "DeprecatedFeeFuse"}],
        }, path=cfg.path)
        snapshot_id = snap()
        try:
            _send(w3, APPOINTED, vault, _calldata("addFuses(address[])", ["address[]"], [[deprecated]]))
            deprecated_report = verify(
                deprecated_cfg, deploy_ctx, session, instance_dict, since_block=since,
            )
            print("deprecated-fuse report:\n" + _report_text(deprecated_report), flush=True)
            named = any(
                msg.lower().startswith("check_fuses:")
                and deprecated.lower() in msg.lower()
                and "deprecated" in msg.lower()
                for msg in deprecated_report["fail"]
            )
            warned_by_row = any(
                msg.lower().startswith("check_fuses:") and deprecated.lower() in msg.lower()
                for msg in deprecated_report["warn"]
            )
            if not named or warned_by_row:
                proof_gaps.append(
                    "declared deprecated-but-whitelisted fuse must fail, not warn\n"
                    + _report_text(deprecated_report)
                )
        finally:
            revert(snapshot_id)
        if proof_gaps:
            raise AssertionError("verifier-row regressions missing:\n\n" + "\n\n".join(proof_gaps))


        def broken(mutate, needle: str, what: str) -> None:
            snapshot_id = snap()
            try:
                mutate()
                report = verify(cfg, deploy_ctx, session, instance_dict, since_block=since)
                _assert_contains(report, "fail", needle, what)
            finally:
                revert(snapshot_id)

        broken(
            lambda: _send(w3, APPOINTED, vault, _calldata("addFuses(address[])", ["address[]"], [[extra]])),
            f"extra fuse {extra}",
            "extra whitelisted fuse",
        )
        broken(
            lambda: _send(w3, APPOINTED, vault, _calldata("addFuses(address[])", ["address[]"], [[WETH]])),
            "not in the Fuse Whitelist",
            "non-whitelisted fuse",
        )
        # A mutant that warns on every inactive balance fuse still passes the
        # factory-warning assertion above. This plant is a different address,
        # deprecated on market 1, and the row must fail it.
        balance_status = read_fuse_statuses(
            w3, deploy_ctx.fuse_whitelist, [("AaveV3BalanceFuse", DEPRECATED_BALANCE)],
        )[0]
        if balance_status.state != STATE_DEPRECATED or not balance_status.listed:
            raise RuntimeError(
                f"AaveV3BalanceFuse {DEPRECATED_BALANCE} is not a listed deprecated fuse: {balance_status}"
            )
        snapshot_id = snap()
        try:
            _send(w3, APPOINTED, vault, _calldata(
                "addBalanceFuse(uint256,address)", ["uint256", "address"], [1, DEPRECATED_BALANCE],
            ))
            balance_report = verify(cfg, deploy_ctx, session, instance_dict, since_block=since)
            print("deprecated-balance report:\n" + _report_text(balance_report), flush=True)
            named = any(
                msg.lower().startswith("check_fuses:")
                and "balance fuse" in msg.lower()
                and DEPRECATED_BALANCE.lower() in msg.lower()
                and "deprecated" in msg.lower()
                for msg in balance_report["fail"]
            )
            mislabeled = any(
                DEPRECATED_BALANCE.lower() in msg.lower() and "factory-planted" in msg.lower()
                for msg in balance_report["warn"]
            )
            if not named or mislabeled:
                raise AssertionError(
                    "deprecated balance fuse must fail, not warn as factory-planted\n"
                    + _report_text(balance_report)
                )
        finally:
            revert(snapshot_id)
        missing = StrategyConfig(raw={
            **cfg.raw,
            "fuses": [*cfg.raw["fuses"], {"name": "MissingProbeFuse"}],
        }, path=cfg.path)
        deploy_ctx.set_fuse_override("MissingProbeFuse", extra)
        missing_report = verify(missing, deploy_ctx, session, instance_dict, since_block=since)
        _assert_contains(missing_report, "fail", "missing declared fuse", "declared fuse absent on-chain")

        snapshot_id = snap()
        try:
            _grant(w3, access_manager, APPOINTED, guardian, STRAY, 0)
            stray_report = verify(cfg, deploy_ctx, session, instance_dict, since_block=since)
            _assert_contains(stray_report, "fail", "unexpected role holder", "planted extra role holder")
            _assert_contains(stray_report, "fail", STRAY, "planted holder address")
            _assert_contains(stray_report, "ok", "check_fuses:", "fuse row still passes with an extra holder")
        finally:
            revert(snapshot_id)
        print("regressions passed", flush=True)
    finally:
        proc.kill()
        proc.wait(timeout=10)
        log.close()
