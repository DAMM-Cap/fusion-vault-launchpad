"""SDK contract smoke: drive real step code through the installed ipor-fusion SDK.

`import-smoke` proves the modules import, but the steps only touch the SDK's wrapper API
when they broadcast: an SDK major that changes how wrappers are built or how a call is
sent (4.0 made wrappers context-free: `PlasmaVault(address)`, `.send(ctx)`) passes the
imports and fails on the first live transaction. This script runs steps 01c, 06 and 10
in broadcast mode on a real `Web3Context` with a key, over an in-memory node, with the
pipeline's own nonce and target-guard patches installed, then decodes every signed
transaction and checks its target, calldata and nonce against an independent encoding.

It also opens a Polygon session through `Web3Context.from_url` (anvil chain id 137, or a
local stub that reports 137 when anvil is not installed). 4.4.0 already injects the PoA
middleware there; a second inject raises Web3ValueError. It also checks that `nonce=`
reaches `build_transaction` on the impersonated, capture and browser send wrappers.

    python tools/sdk_smoke.py     # exit 0 = every check passed
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        self.impersonated: list[dict] = []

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

    def _anvil_impersonateAccount(self, _addr):
        return None

    def _anvil_setBalance(self, _addr, _bal):
        return None

    def _eth_sendTransaction(self, tx):
        tx_hash = "0x" + "11" * 32
        self.receipts[tx_hash] = _receipt(tx_hash, tx.get("from"), tx.get("to"))
        self.impersonated.append(tx)
        return tx_hash


def sent(node: MemoryNode) -> list[tuple[str, bytes, int]]:
    out = []
    for raw in node.raw_txs:
        tx = TypedTransaction.from_bytes(HexBytes(raw)).as_dict()
        out.append((Web3.to_checksum_address(tx["to"]), bytes(tx["data"]), int(tx["nonce"])))
    return out


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_chain(url: str, chain_id: int, timeout_s: float = 20.0) -> None:
    deadline = time.time() + timeout_s
    last = "no response"
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}).encode()
    while time.time() < deadline:
        try:
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                answered = int(json.loads(resp.read())["result"], 16)
            if answered == chain_id:
                return
            last = f"chain {answered}"
        except Exception as exc:
            last = str(exc)
        time.sleep(0.1)
    raise RuntimeError(f"{url} did not report chain {chain_id}: {last}")


def _poa_endpoint() -> tuple[str, object, str]:
    if shutil.which("anvil"):
        port = _free_port()
        proc = subprocess.Popen(
            ["anvil", "--chain-id", "137", "--port", str(port), "--silent"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        url = f"http://127.0.0.1:{port}"

        def stop() -> None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

        try:
            _wait_for_chain(url, 137)
        except Exception:
            stop()
            raise
        return url, stop, "anvil"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            req = json.loads(raw)
            method = req.get("method")
            result = {
                "eth_chainId": hex(137),
                "web3_clientVersion": "smoke/poa-stub",
                "net_version": "137",
            }.get(method)
            if result is None:
                payload = {"jsonrpc": "2.0", "id": req.get("id"), "error": {"code": -32601, "message": method}}
            else:
                payload = {"jsonrpc": "2.0", "id": req.get("id"), "result": result}
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, name="poa-stub", daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    return url, server.shutdown, "stub"


def check_poa_session(failures: list[str]) -> str:
    from deploy.config import StrategyConfig
    from deploy.context import load_context
    from deploy.sdk_session import open_session

    url, stop, kind = _poa_endpoint()
    saved_rpc = os.environ.get("RPC_URL")
    saved_key = os.environ.get("DEPLOYER_PRIVATE_KEY")
    os.environ["RPC_URL"] = url
    os.environ.pop("DEPLOYER_PRIVATE_KEY", None)
    try:
        cfg = StrategyConfig(raw={
            "meta": {"name": "poa-smoke"},
            "chain": {"id": 137, "context": "polygon-fusion"},
            "execution": {"gas_multiplier": 1.25, "state_file": ".deploy-state/poa-smoke.json"},
            "vault": {"initial_owner_override": "0x" + "11" * 20},
        }, path=Path("strategies/poa-smoke.json"))
        session = open_session(cfg, load_context("polygon-fusion", chain_id=137), broadcast=False)
        chain = int(session.ctx.web3.eth.chain_id)
        if chain != 137:
            failures.append(f"polygon open_session reported chain {chain}")
    except Exception as exc:
        failures.append(f"polygon open_session via {kind} crashed: {type(exc).__name__}: {exc}")
    finally:
        if saved_rpc is None:
            os.environ.pop("RPC_URL", None)
        else:
            os.environ["RPC_URL"] = saved_rpc
        if saved_key is None:
            os.environ.pop("DEPLOYER_PRIVATE_KEY", None)
        else:
            os.environ["DEPLOYER_PRIVATE_KEY"] = saved_key
        stop()
    return kind


def _receipt(tx_hash: str, sender, to) -> dict:
    return {
        "transactionHash": tx_hash, "transactionIndex": "0x0", "blockHash": "0x" + "ab" * 32,
        "blockNumber": "0x1", "from": sender, "to": to, "cumulativeGasUsed": hex(21_000),
        "gasUsed": hex(21_000), "effectiveGasPrice": hex(10**9), "contractAddress": None,
        "logs": [], "logsBloom": "0x" + "00" * 256, "status": "0x1", "type": "0x2",
    }


def check_nonce_forwarding(ctx, session, failures: list[str]) -> None:
    from deploy.browser_signer import BrowserSigner
    from deploy.cli import _install_capture
    from deploy.sdk_session import _install_impersonated_send

    saved_send = ctx.send
    forwarded: list[int | None] = []
    orig_build = ctx.build_transaction

    def recording_build(to, data, *, block="latest", nonce=None):
        forwarded.append(nonce)
        return orig_build(to, data, block=block, nonce=nonce)

    def recording_send(to, data, *, nonce=None):
        forwarded.append(nonce)
        return {"gasUsed": 1, "transactionHash": HexBytes("0x" + "ab" * 32), "status": 1}

    ctx.send = recording_send
    capture = Path(tempfile.mkstemp(prefix="sdk-smoke-capture-", suffix=".jsonl")[1])
    os.environ["DEPLOY_CAPTURE"] = str(capture)
    try:
        _install_capture(session)
        session.ctx.send(VAULT, b"\x01", nonce=7)
        if forwarded != [7]:
            failures.append(f"capture_send forwarded {forwarded}, expected [7]")
    except TypeError as exc:
        failures.append(f"capture_send rejected nonce=: {exc}")
    finally:
        os.environ.pop("DEPLOY_CAPTURE", None)
        capture.unlink(missing_ok=True)
        ctx.send = saved_send
        forwarded.clear()

    ctx.build_transaction = recording_build
    try:
        _install_impersonated_send(ctx)
        ctx.send(VAULT, b"\x02", nonce=8)
        if forwarded != [8]:
            failures.append(f"impersonated_send forwarded {forwarded}, expected [8]")
    except TypeError as exc:
        failures.append(f"impersonated_send rejected nonce=: {exc}")
    except Exception as exc:
        failures.append(f"impersonated_send failed: {type(exc).__name__}: {exc}")
    finally:
        ctx.build_transaction = orig_build
        ctx.send = saved_send
        forwarded.clear()

    ctx.build_transaction = recording_build
    browser_hash = "0x" + "cd" * 32
    ctx.web3.provider.receipts[browser_hash] = _receipt(browser_hash, ctx.signer, VAULT)

    class Queue:
        account = Account.from_key(KEY).address

        def submit(self, built, label, **_kw):
            self.built = built
            return SimpleNamespace(id=1)

        def wait(self, _pending, _timeout):
            return browser_hash

    try:
        BrowserSigner(Queue(), log=lambda *_a, **_k: None).install(ctx)
        ctx.send(VAULT, b"\x03", nonce=9)
        if forwarded != [9]:
            failures.append(f"browser_send forwarded {forwarded}, expected [9]")
    except TypeError as exc:
        failures.append(f"browser_send rejected nonce=: {exc}")
    except Exception as exc:
        failures.append(f"browser_send failed: {type(exc).__name__}: {exc}")
    finally:
        ctx.build_transaction = orig_build
        ctx.send = saved_send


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

    check_nonce_forwarding(ctx, session, failures)
    check_unverified_exit(failures)
    poa = check_poa_session(failures)

    for f in failures:
        print(f"FAIL {f}")
    if not failures:
        print(f"sdk smoke ok: {len(got)} transactions through the SDK wrappers, nonces {[n for *_, n in got]}, "
              f"guard refused a codeless target, nonce= forwarded, unverified exit clean, polygon session via {poa}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
