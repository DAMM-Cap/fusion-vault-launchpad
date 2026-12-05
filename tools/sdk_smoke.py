"""SDK contract smoke: drive real step code through the installed ipor-fusion SDK, no chain.

`import-smoke` proves the modules import, but the steps only touch the SDK's wrapper API
when they broadcast: an SDK major that changes how wrappers are built or how a call is
sent (4.0 made wrappers context-free: `PlasmaVault(address)`, `.send(ctx)`) passes the
imports and fails on the first live transaction. This script runs steps 01c, 06 and 10
in broadcast mode on a real `Web3Context` with a key, over an in-memory node, with the
pipeline's own nonce and target-guard patches installed, then decodes every signed
transaction and checks its target, calldata and nonce against an independent encoding.

    python tools/sdk_smoke.py     # exit 0 = every check passed
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from eth_abi import encode
from eth_account import Account
from eth_account.typed_transactions import TypedTransaction
from eth_utils import function_signature_to_4byte_selector as sel, keccak
from hexbytes import HexBytes
from web3 import Web3
from web3.providers import BaseProvider

from ipor_fusion.core.context import Web3Context

from deploy.plan import RunRecorder
from deploy.sdk_session import _install_monotonic_nonce, _install_target_guard
from deploy.state import DeployState
from deploy.steps import s01c_total_supply_cap, s06_withdraw_manager, s10_whitelist

CHAIN_ID = 8453
KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"  # anvil account #0 (public)
VAULT = Web3.to_checksum_address("0x" + "11" * 20)
WITHDRAW_MANAGER = Web3.to_checksum_address("0x" + "22" * 20)
ACCESS_MANAGER = Web3.to_checksum_address("0x" + "33" * 20)
CODELESS = Web3.to_checksum_address("0x" + "44" * 20)
INVESTOR = Web3.to_checksum_address("0x" + "55" * 20)
SHARE_DECIMALS = 8


class MemoryNode(BaseProvider):
    """Answers the JSON-RPC calls a key-signed `Web3Context.send` makes; keeps every raw tx.

    `eth_getTransactionCount` always answers 0, like a lagging load-balanced backend, so
    consecutive nonces come only from the pipeline's monotonic-nonce patch."""

    def __init__(self):
        super().__init__()
        self.raw_txs: list[bytes] = []
        self.receipts: dict[str, dict] = {}

    def make_request(self, method, params):
        handler = getattr(self, "_" + method, None)
        if handler is None:
            raise NotImplementedError(f"MemoryNode does not answer {method}")
        return {"jsonrpc": "2.0", "id": 1, "result": handler(*params)}

    def _eth_chainId(self):
        return hex(CHAIN_ID)

    def _eth_getTransactionCount(self, _addr, _block):
        return "0x0"

    def _eth_getCode(self, addr, _block):
        return "0x" if Web3.to_checksum_address(addr) == CODELESS else "0x6001"

    def _eth_call(self, tx, _block):
        if tx.get("data", tx.get("input", "")).startswith("0x" + sel("decimals()").hex()):
            return "0x" + encode(["uint8"], [SHARE_DECIMALS]).hex()
        return "0x" + "00" * 32

    def _eth_estimateGas(self, _tx, *_block):
        return hex(100_000)

    def _eth_maxPriorityFeePerGas(self):
        return hex(10**9)

    def _eth_gasPrice(self):
        return hex(2 * 10**9)

    def _eth_getBlockByNumber(self, _tag, _full):
        return {"number": "0x1", "hash": "0x" + "ab" * 32, "parentHash": "0x" + "00" * 32,
                "timestamp": "0x1", "baseFeePerGas": hex(10**9), "gasLimit": hex(30_000_000),
                "gasUsed": "0x0", "transactions": [], "miner": "0x" + "00" * 20,
                "difficulty": "0x0", "extraData": "0x", "logsBloom": "0x" + "00" * 256,
                "nonce": "0x" + "00" * 8, "sha3Uncles": "0x" + "00" * 32, "size": "0x0",
                "stateRoot": "0x" + "00" * 32, "receiptsRoot": "0x" + "00" * 32,
                "transactionsRoot": "0x" + "00" * 32, "uncles": []}

    def _eth_sendRawTransaction(self, raw):
        raw_bytes = bytes.fromhex(raw[2:])
        self.raw_txs.append(raw_bytes)
        tx = TypedTransaction.from_bytes(HexBytes(raw_bytes)).as_dict()
        tx_hash = "0x" + keccak(raw_bytes).hex()
        self.receipts[tx_hash] = {
            "transactionHash": tx_hash, "transactionIndex": "0x0", "blockHash": "0x" + "ab" * 32,
            "blockNumber": "0x1", "from": Account.from_key(KEY).address,
            "to": Web3.to_checksum_address(tx["to"]), "cumulativeGasUsed": hex(50_000),
            "gasUsed": hex(50_000), "effectiveGasPrice": hex(2 * 10**9), "contractAddress": None,
            "logs": [], "logsBloom": "0x" + "00" * 256, "status": "0x1", "type": "0x2",
        }
        return tx_hash

    def _eth_getTransactionReceipt(self, tx_hash):
        return self.receipts.get(tx_hash)


def sent(node: MemoryNode) -> list[tuple[str, bytes, int]]:
    out = []
    for raw in node.raw_txs:
        tx = TypedTransaction.from_bytes(HexBytes(raw)).as_dict()
        out.append((Web3.to_checksum_address(tx["to"]), bytes(tx["data"]), int(tx["nonce"])))
    return out


def check_unverified_exit(failures: list[str]) -> None:
    from deploy.cli import abandon_unverified_rehearsal

    signer = None

    def old_linger():
        signer.linger(0)  # the closure main() installs; signer is None on a key run

    try:
        old_linger()
        failures.append("the old linger closure did not raise AttributeError")
    except AttributeError as exc:
        if "linger" not in str(exc):
            failures.append(f"old linger crash was not the missing method: {exc}")
    try:
        abandon_unverified_rehearsal(signer=None, linger=old_linger, verification_fails=0, rehearsal_fails=2)
        failures.append("unverified rehearsal returned instead of exiting")
    except SystemExit as exc:
        expected = "NOT VERIFIED: verification fails=0, rehearsal fails=2."
        if exc.code != expected:
            failures.append(f"unverified exit was {exc.code!r}")
    except AttributeError:
        failures.append("unverified rehearsal still calls linger when there is no signer")
    called: list[str] = []
    try:
        abandon_unverified_rehearsal(
            signer=object(), linger=lambda: called.append("yes"), verification_fails=1, rehearsal_fails=0,
        )
    except SystemExit:
        pass
    if called != ["yes"]:
        failures.append("a browser signer was not given the page to linger")


def main() -> int:
    node = MemoryNode()
    ctx = Web3Context(Web3(node), CHAIN_ID, private_key=KEY)
    _install_monotonic_nonce(ctx)
    _install_target_guard(ctx)

    raw = {
        "vault": {"symbol": "smokeUSD", "total_supply_cap_underlying": "1000"},
        "withdraw_manager": {"window_seconds": 86400},
        "whitelist": {"enabled_at_launch": True, "initial_accounts": [INVESTOR]},
        "roles": {"execution_delay_seconds": 0},
    }
    cfg = SimpleNamespace(raw=raw)
    session = SimpleNamespace(ctx=ctx, recorder=RunRecorder(
        strategy="sdk-smoke", config_hash="0", mode="broadcast", chain_id=CHAIN_ID,
        rpc_source="memory", signer=ctx.signer, gas_multiplier=1.25, context="none"))
    instance = {"plasma_vault": VAULT, "withdraw_manager": WITHDRAW_MANAGER, "access_manager": ACCESS_MANAGER}
    state = DeployState(config_hash="0")
    for step in (s01c_total_supply_cap, s06_withdraw_manager, s10_whitelist):
        step.run(cfg, None, session, instance, state, True)

    expected = [
        (VAULT, sel("setTotalSupplyCap(uint256)") + encode(["uint256"], [1000 * 10**SHARE_DECIMALS]), 0),
        (WITHDRAW_MANAGER, sel("updateWithdrawWindow(uint256)") + encode(["uint256"], [86400]), 1),
        (ACCESS_MANAGER, sel("grantRole(uint64,address,uint32)") + encode(["uint64", "address", "uint32"], [800, INVESTOR, 0]), 2),
    ]
    failures = []
    got = sent(node)
    if got != expected:
        failures.append("signed transactions differ:\n  got      " + "\n           ".join(
            f"{t} {d.hex()} nonce={n}" for t, d, n in got) + "\n  expected " + "\n           ".join(
            f"{t} {d.hex()} nonce={n}" for t, d, n in expected))
    steps_done = [r.step for r in state.completed_steps]
    if steps_done != [s01c_total_supply_cap.NAME, s06_withdraw_manager.NAME, s10_whitelist.NAME]:
        failures.append(f"state recorded {steps_done}")
    if not all(a.executed and a.tx_hash for a in session.recorder.actions):
        failures.append("a recorder action is not marked executed with a tx hash")

    try:
        ctx.send(CODELESS, b"\x00")
        failures.append("target guard let a transaction to a codeless address through")
    except RuntimeError:
        pass
    if len(node.raw_txs) != len(expected):
        failures.append("the guarded transaction reached the node")

    check_unverified_exit(failures)

    for f in failures:
        print(f"FAIL {f}")
    if not failures:
        print(f"sdk smoke ok: {len(got)} transactions through the SDK wrappers, nonces {[n for *_, n in got]}, "
              f"guard refused a codeless target, unverified exit clean")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
