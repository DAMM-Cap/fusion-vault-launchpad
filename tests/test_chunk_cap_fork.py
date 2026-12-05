"""E2E on a mainnet anvil fork: a large real setup is split into packed transactions that each fit the
mainnet caps (EIP-7825 gas, 128 KiB signed bytes), the first chunk really executes, and an oversized
single action fails loudly. Skipped without ETH_RPC_URL (a mainnet RPC, read from the environment only) or anvil."""
import json
import os
import subprocess

import pytest

pytest.importorskip("ipor_fusion")
RPC = os.environ.get("ETH_RPC_URL")
if not RPC:
    pytest.skip("set ETH_RPC_URL to a mainnet RPC to run the fork test", allow_module_level=True)

from eth_account import Account
from eth_utils import to_checksum_address
from ipor_fusion.core.access import AccessManager
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.fusion_factory import FusionFactory
from web3 import Web3

from deploy import batch
from deploy.tx_limits import signed_tx_size_bound

FACTORY = "0xcd05909C4A1F8E501e4ED554cEF4Ed5E48D9b852"      # v11 FusionFactory proxy, Ethereum mainnet
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
DEPLOYER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"      # anvil account 0, unlocked on the fork
ROLE = 100                                                   # ATOMIST_ROLE: administered by the OWNER role the deployer holds
GAS_CAP, BYTE_CAP = 16_777_216, 131_072
GAS_MULTIPLIER = 1.5                                          # above the SDK default, so a fixed 80% budget would sign over EIP-7825
ANVIL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"  # anvil account 0, public dev key


@pytest.fixture(scope="module")
def fork():
    try:
        binary = batch.anvil_binary()
    except RuntimeError as e:
        pytest.skip(str(e))
    port = batch._free_port()
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen([binary, "--fork-url", RPC, "--port", str(port), "--auto-impersonate", "--silent"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        batch._wait_rpc(url)
        w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 120}))
        assert w3.eth.chain_id == 1, "ETH_RPC_URL must be an Ethereum mainnet RPC"
        yield w3
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="module")
def vault(fork):
    """A real vault cloned from the live factory by the deployer, who then holds the owner role."""
    call = FusionFactory(to_checksum_address(FACTORY)).clone("Chunk cap", "CCAP", to_checksum_address(WETH), 0, DEPLOYER, 1)
    h = fork.eth.send_transaction({"from": DEPLOYER, "to": FACTORY, "data": call.calldata, "gas": 15_000_000})
    receipt = fork.eth.wait_for_transaction_receipt(h)
    assert receipt["status"] == 1
    return FusionFactory(to_checksum_address(FACTORY)).decode_clone_receipt(receipt)


def _grant(am, i):
    account = to_checksum_address("0x" + f"{i + 1:040x}")
    return account, AccessManager(am).grant_role(ROLE, account, 0).calldata


def _record(fork, am, calls_to, data, label, step):
    gas = fork.eth.estimate_gas({"from": DEPLOYER, "to": calls_to, "data": data})
    return {"to": calls_to, "data": "0x" + bytes(data).hex(), "value": "0x0", "gas_used": gas, "step": step, "label": label}


def test_large_mainnet_setup_is_chunked_inside_both_caps_and_executes(fork, vault):
    am = str(vault.access_manager)
    grants = [_grant(am, i) for i in range(400)]
    recorded = [_record(fork, am, am, d, f"grantRole#{i}", f"grant{i:03d}") for i, (_, d) in enumerate(grants)]
    # real vault calls with large calldata (a big substrate or fuse list): 3 x ~110 KB must not share a transaction
    fat = [{"to": str(vault.plasma_vault), "data": "0x" + "ab" * 110_000, "value": "0x0", "gas_used": 400_000,
            "step": f"fat{i}", "label": f"fat#{i}"} for i in range(3)]
    clone = [{"to": FACTORY, "data": "0x" + FusionFactory(to_checksum_address(FACTORY)).clone(
        "x", "x", to_checksum_address(WETH), 0, DEPLOYER, 1).calldata.hex(), "value": "0x0", "gas_used": 9_860_000,
        "step": "01_clone", "label": "clone"}]
    calls = clone + recorded[:200] + fat + recorded[200:]

    limit = batch.batch_gas_limit(fork.eth.chain_id, fork.eth.get_block("latest")["gasLimit"])
    assert limit == GAS_CAP
    txs = batch.access_manager_txs(calls, am, {str(vault.plasma_vault)}, limit, chain_id=fork.eth.chain_id, gas_multiplier=GAS_MULTIPLIER)
    plan = batch.chunk_plan(txs, batch.batch_caps(fork.eth.chain_id, limit, gas_multiplier=GAS_MULTIPLIER), chain_id=fork.eth.chain_id)
    json.dumps(plan)                                                    # the plan the CLI prints
    print("\nchunk plan:", json.dumps({k: v for k, v in plan.items() if k != "chunks"}))
    for i, c in enumerate(plan["chunks"], 1):
        print(f"  chunk {i}: gas {c['gas_used']:,} · <= {c['signed_bytes']:,} signed bytes · {len(c['calls'])} call(s) · {c['label']}")

    assert len(txs) >= 5 and plan["gas_multiplier"] == GAS_MULTIPLIER
    assert [c["step"] for t in txs for c in t["calls"]] == [c["step"] for c in calls]          # order preserved
    assert all(t["gas_used"] <= plan["gas_budget"] for t in txs)
    key = Account.create().key
    for t in txs:
        signed = Account.sign_transaction({"type": 2, "chainId": 1, "nonce": 7, "maxPriorityFeePerGas": 10**9, "maxFeePerGas": 10**11,
                                           "gas": t["gas_used"], "to": to_checksum_address(t["to"]), "value": 0,
                                           "data": bytes.fromhex(t["data"][2:]), "accessList": []}, key)
        assert len(signed.raw_transaction) <= t["signed_bytes"] <= BYTE_CAP
    assert all(sum(c["step"].startswith("fat") for c in t["calls"]) <= 1 for t in txs)      # the fat calls never share a transaction
    assert sum(c["step"].startswith("fat") for t in txs for c in t["calls"]) == 3

    first = next(t for t in txs if t["to"].lower() == am.lower() and all(c["to"].lower() == am.lower() for c in t["calls"]))
    ctx = Web3Context.from_url(fork.provider.endpoint_uri, private_key=ANVIL_KEY, gas_multiplier=GAS_MULTIPLIER)
    built = ctx.build_transaction(to_checksum_address(first["to"]), bytes.fromhex(first["data"][2:]))
    signed = Account.sign_transaction({"type": 2, "chainId": built["chainId"], "nonce": built["nonce"], "gas": built["gas"],
                                      "maxFeePerGas": built["maxFeePerGas"], "maxPriorityFeePerGas": built["maxPriorityFeePerGas"],
                                      "to": built["to"], "value": 0, "data": built["data"]}, ANVIL_KEY)
    h = fork.eth.send_raw_transaction(signed.raw_transaction)
    mined = fork.eth.get_transaction(h)
    assert int(mined["gas"]) == int(built["gas"]) <= GAS_CAP              # the gas the real send path signs, not a hand-made limit
    assert fork.eth.wait_for_transaction_receipt(h)["status"] == 1
    for account, _ in grants[:len(first["calls"])]:
        out = fork.eth.call({"to": am, "data": AccessManager(am).has_role(ROLE, account).calldata})
        assert int.from_bytes(out[:32], "big") == 1, f"{account} did not receive role {ROLE}"
    after = grants[len(first["calls"])][0]
    out = fork.eth.call({"to": am, "data": AccessManager(am).has_role(ROLE, after).calldata})
    assert int.from_bytes(out[:32], "big") == 0                          # the chunk carried exactly its own calls


def test_oversized_single_actions_fail_loudly(fork, vault):
    am, v = str(vault.access_manager), str(vault.plasma_vault)
    big_bytes = {"to": v, "data": "0x" + "ab" * 200_000, "value": "0x0", "gas_used": 100_000, "step": "big", "label": "200 KB vault call"}
    with pytest.raises(RuntimeError, match=r"131,072 signed bytes"):
        batch.access_manager_txs([big_bytes], am, {v}, GAS_CAP, chain_id=1, gas_multiplier=1.25)
    big_gas = {"to": v, "data": "0x1234", "value": "0x0", "gas_used": GAS_CAP + 1, "step": "big", "label": "17M gas vault call"}
    with pytest.raises(RuntimeError, match=r"16,777,216 gas"):
        batch.access_manager_txs([big_gas], am, {v}, GAS_CAP, chain_id=1, gas_multiplier=1.25)
    assert signed_tx_size_bound(b"\xab" * 200_000) > BYTE_CAP
