"""Mode A handoff, proved on an anvil mainnet fork. Not collected by pytest.

    ETH_RPC_URL=... .venv/bin/python rehearsals/mode_a_handoff_fork.py

Clones a vault from the live FusionFactory, bootstraps the deployer, and runs
``13_mode_a_handoff``. Asserts:

* after the handoff the deployer holds no role, every grant has its delay, floors are set
* a missing owner grant raises before any transaction (deployer nonce unchanged)
* a rerun sends nothing
* a handoff whose grant delay is below the floor, sent as one transaction, reverts
  and leaves the deployer holding every role it held before
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

from eth_abi import decode as abi_decode
from eth_account import Account
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

from deploy.handoff import (
    GRANT_ROLE_SELECTOR,
    HandoffRefused,
    build_handoff,
    encode_multicall,
    handoff_problems,
)
from deploy.plan import RunRecorder
from deploy.state import DeployState
from deploy.steps import s13_mode_a_handoff as handoff_step
from ipor_fusion.config.roles import Roles
from ipor_fusion.core.access import AccessManager
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.fusion_factory import FusionFactory

FACTORY = Web3.to_checksum_address("0xcd05909C4A1F8E501e4ED554cEF4Ed5E48D9b852")
WETH = Web3.to_checksum_address("0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2")
ANVIL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
ATOMIST_FLOOR = 3 * 86400
OWNER_FLOOR = 14 * 86400
HAS_ROLE = function_signature_to_4byte_selector("hasRole(uint64,address)")
GET_FLOOR = function_signature_to_4byte_selector("getMinimalExecutionDelayForRole(uint64)")


def _fail(msg: str) -> None:
    print(f"FAIL {msg}", file=sys.stderr)
    raise SystemExit(1)


def _ok(msg: str) -> None:
    print(f"ok   {msg}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_anvil(rpc: str) -> tuple[subprocess.Popen, str]:
    port = _free_port()
    proc = subprocess.Popen(
        ["anvil", "--fork-url", rpc, "--port", str(port), "--chain-id", "1", "--silent"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 120
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read().decode() if proc.stderr else ""
            _fail(f"anvil exited {proc.returncode}: {err[-500:]}")
        try:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 5}))
            if w3.eth.chain_id == 1:
                return proc, url
        except Exception as exc:
            last = str(exc)
        time.sleep(0.5)
    proc.terminate()
    _fail(f"anvil did not answer on {url}: {last}")
    raise AssertionError("unreachable")


def _role_id(name: str) -> int:
    return int(getattr(Roles, name))


def _has_role(web3: Web3, am: str, role_id: int, account: str) -> tuple[bool, int]:
    data = HAS_ROLE + role_id.to_bytes(32, "big") + b"\x00" * 12 + bytes.fromhex(account[2:])
    raw = web3.eth.call({"to": am, "data": data})
    return int.from_bytes(raw[:32], "big") != 0, int.from_bytes(raw[32:64], "big")


def _floor(web3: Web3, am: str, role_id: int) -> int:
    data = GET_FLOOR + role_id.to_bytes(32, "big")
    return int.from_bytes(web3.eth.call({"to": am, "data": data})[:32], "big")


def _snapshot(web3: Web3, am: str, account: str, names: list[str]) -> dict:
    return {
        name: {
            "member": _has_role(web3, am, _role_id(name), account)[0],
            "floor": _floor(web3, am, _role_id(name)),
        }
        for name in names
    }


def _session(ctx: Web3Context, signer: str) -> SimpleNamespace:
    return SimpleNamespace(
        signer=signer,
        ctx=ctx,
        options={},
        recorder=RunRecorder(
            strategy="mode-a-handoff",
            config_hash="fork",
            mode="broadcast",
            chain_id=1,
            rpc_source="anvil",
            signer=signer,
            gas_multiplier=1.25,
            context="mainnet-ethereum-fusion",
        ),
    )


def _raw(owner: str, atomist: str, guardian: str, alpha: str, *, owner_grant: bool = True) -> dict:
    grants = []
    if owner_grant:
        grants.append({"role": "OWNER_ROLE", "account": owner, "execution_delay_seconds": OWNER_FLOOR})
    grants.extend([
        {"role": "ATOMIST_ROLE", "account": atomist, "execution_delay_seconds": ATOMIST_FLOOR},
        {"role": "GUARDIAN_ROLE", "account": guardian, "execution_delay_seconds": 0},
        {"role": "ALPHA_ROLE", "account": alpha, "execution_delay_seconds": 0},
    ])
    return {
        "vault": {"deployer_temporary_owner": True, "initial_owner_override": owner},
        "roles": {
            "execution_delay_seconds": 0,
            "minimal_execution_delays": [
                {"role": "ATOMIST_ROLE", "delay_seconds": ATOMIST_FLOOR},
                {"role": "OWNER_ROLE", "delay_seconds": OWNER_FLOOR},
            ],
            "grants": grants,
        },
        "price_feeds": [],
        "instant_withdrawal": {"order": []},
        "pre_hooks": [],
    }


def _corrupt_atomist_delay(calldata: bytes) -> bytes:
    """The step's multicall with the ATOMIST grant delay forced to 0, below its floor."""
    (payloads,) = abi_decode(["bytes[]"], calldata[4:])
    patched = []
    found = False
    for payload in payloads:
        if payload[:4] == GRANT_ROLE_SELECTOR and int.from_bytes(payload[4:36], "big") == _role_id("ATOMIST_ROLE"):
            patched.append(payload[:4 + 32 + 32] + (0).to_bytes(32, "big"))
            found = True
        else:
            patched.append(payload)
    if not found:
        _fail("valid plan had no ATOMIST grant to corrupt")
    return encode_multicall(patched)


def _send_raw(web3: Web3, key: str, to: str, data: bytes) -> dict:
    account = Account.from_key(key)
    tx = {
        "to": to,
        "data": data,
        "gas": 4_000_000,
        "gasPrice": web3.eth.gas_price,
        "nonce": web3.eth.get_transaction_count(account.address),
        "chainId": 1,
    }
    signed = Account.sign_transaction(tx, key)
    tx_hash = web3.eth.send_raw_transaction(signed.raw_transaction)
    return web3.eth.wait_for_transaction_receipt(tx_hash)


def main() -> None:
    rpc = os.environ.get("ETH_RPC_URL")
    if not rpc:
        _fail("ETH_RPC_URL is not set")
    proc, url = _start_anvil(rpc)
    try:
        _run(url)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _run(url: str) -> None:
    web3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 120}))
    deployer = Web3.to_checksum_address(Account.from_key(ANVIL_KEY).address)
    accounts = web3.eth.accounts
    owner, atomist, guardian, alpha = (Web3.to_checksum_address(a) for a in accounts[1:5])
    ctx = Web3Context(web3, 1, private_key=ANVIL_KEY)
    print(f"fork {url} deployer={deployer} appointed_owner={owner}")

    # --- missing owner grant: refuse before any transaction ---
    nonce_before = web3.eth.get_transaction_count(deployer)
    missing = _raw(owner, atomist, guardian, alpha, owner_grant=False)
    assert handoff_problems(missing, deployer), "missing owner grant must be a problem"
    try:
        handoff_step.run(
            SimpleNamespace(raw=missing), None, _session(ctx, deployer), None,
            DeployState(config_hash="missing"), True,
        )
    except HandoffRefused as exc:
        _ok(f"missing owner grant refused before send: {exc}")
    else:
        _fail("missing owner grant did not refuse")
    nonce_after = web3.eth.get_transaction_count(deployer)
    if nonce_after != nonce_before:
        _fail(f"missing owner grant sent a transaction (nonce {nonce_before} -> {nonce_after})")
    _ok(f"missing owner grant: deployer nonce unchanged at {nonce_after}")

    # --- clone + bootstrap ---
    factory = FusionFactory(FACTORY)
    print("cloning from FusionFactory...")
    receipt = factory.clone("Mode A Handoff", "maH", WETH, 1, deployer, 1).send(ctx)
    inst = factory.decode_clone_receipt(receipt)
    vault = Web3.to_checksum_address(inst.plasma_vault)
    am = Web3.to_checksum_address(inst.access_manager)
    print(f"cloned vault={vault} access_manager={am}")
    access = AccessManager(am)
    for name in ("ATOMIST_ROLE", "FUSE_MANAGER_ROLE"):
        access.grant_role(_role_id(name), deployer, 0).send(ctx)
        print(f"bootstrapped {name} -> deployer delay=0")
    instance = {"plasma_vault": vault, "access_manager": am}
    watched = ["OWNER_ROLE", "ATOMIST_ROLE", "FUSE_MANAGER_ROLE", "GUARDIAN_ROLE", "ALPHA_ROLE", "ADMIN_ROLE"]

    # --- one reverting transaction leaves the deployer in control ---
    raw = _raw(owner, atomist, guardian, alpha)
    held = handoff_step._held(web3, am, deployer, handoff_step._role_table())
    valid = build_handoff(raw, deployer=deployer, vault=vault, held_roles=held, role_ids=handoff_step._role_table())
    before = _snapshot(web3, am, deployer, watched)
    bad = _corrupt_atomist_delay(valid.calldata)
    reverted = _send_raw(web3, ANVIL_KEY, am, bad)
    if int(reverted["status"]) != 0:
        _fail(f"below-floor handoff mined successfully: {reverted['transactionHash'].hex()}")
    after = _snapshot(web3, am, deployer, watched)
    if after != before:
        _fail(f"reverted handoff changed roles: before={before} after={after}")
    if not before["OWNER_ROLE"]["member"] or not before["ATOMIST_ROLE"]["member"]:
        _fail(f"deployer did not hold OWNER and ATOMIST before the revert: {before}")
    _ok(
        f"forced failure reverted in one tx {reverted['transactionHash'].hex()}; "
        f"deployer still holds {', '.join(n for n, s in before.items() if s['member'])}"
    )

    # --- the step itself ---
    state = DeployState(config_hash="fork", fusion_instance=instance)
    session = _session(ctx, deployer)
    nonce_before = web3.eth.get_transaction_count(deployer)
    handoff_step.run(SimpleNamespace(raw=raw), None, session, instance, state, True)
    nonce_after = web3.eth.get_transaction_count(deployer)
    if nonce_after != nonce_before + 1:
        _fail(f"handoff did not send exactly one transaction ({nonce_before} -> {nonce_after})")
    action = session.recorder.actions[-1]
    mined = web3.eth.get_transaction(action.tx_hash)
    if bytes(mined["input"]) != valid.calldata:
        _fail("mined handoff input is not the planner's multicall")
    _ok(f"handoff tx {action.tx_hash} gas={action.gas_used} is one multicall")

    held_after = handoff_step._held(web3, am, deployer, handoff_step._role_table())
    if held_after:
        _fail(f"deployer still holds {[name for name, _ in held_after]}")
    _ok("deployer holds no role")

    expected_grants = {
        "OWNER_ROLE": (owner, OWNER_FLOOR),
        "ATOMIST_ROLE": (atomist, ATOMIST_FLOOR),
        "GUARDIAN_ROLE": (guardian, 0),
        "ALPHA_ROLE": (alpha, 0),
    }
    for name, (account, delay) in expected_grants.items():
        member, got = _has_role(web3, am, _role_id(name), account)
        if not member or got != delay:
            _fail(f"{name} -> {account}: member={member} delay={got}, expected {delay}")
        _ok(f"{name} -> {account} delay={got}")
    for name, floor in (("ATOMIST_ROLE", ATOMIST_FLOOR), ("OWNER_ROLE", OWNER_FLOOR)):
        got = _floor(web3, am, _role_id(name))
        if got != floor:
            _fail(f"floor {name}={got}, expected {floor}")
        _ok(f"floor {name}={got}")

    # --- rerun sends nothing ---
    nonce_before = web3.eth.get_transaction_count(deployer)
    handoff_step.run(SimpleNamespace(raw=raw), None, _session(ctx, deployer), instance, state, True)
    if web3.eth.get_transaction_count(deployer) != nonce_before:
        _fail("rerun after success sent a transaction")
    _ok("rerun after success sent nothing (step already recorded)")

    state.completed_steps.clear()
    handoff_step.run(SimpleNamespace(raw=raw), None, _session(ctx, deployer), instance, state, True)
    if web3.eth.get_transaction_count(deployer) != nonce_before:
        _fail("rerun with a fresh state file sent a transaction")
    if not state.has_step(handoff_step.NAME):
        _fail("no-op rerun did not record the step")
    _ok("rerun with no recorded step sent nothing (deployer already holds no role)")
    print("FORK REHEARSAL PASSED")


if __name__ == "__main__":
    main()
