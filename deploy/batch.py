"""Few signatures per vault: simulate the whole deployment on a throwaway fork, then send the recorded
calls packed into the vault's own AccessManager `multicall`.

Every setup call is role-restricted. IPOR's AccessManager (OpenZeppelin) has `multicall(bytes[])` and
`execute(target, data)`: the deployer calls `multicall` once, each entry is a role call on the
AccessManager or `execute(vault / withdraw / price / fee / rewards / context manager, call)`, and the
AccessManager checks the deployer's role for every entry before relaying it. No extra contract, no
Safe, no EIP-7702, and nobody receives a permission the spec does not grant. A multicall is atomic.
Calls to contracts outside the vault (the factory clone, price-feed factories, a child's
AccessManager) stay separate transactions, in their original order.

Flow (`deploy/cli.py`, `--batch` with `--signer browser`, when the wallet reports atomic support):
  1. `simulate`: start anvil on the live RPC, run this strategy there with `--signer impersonate`
     as the deployer, capture every call in order (clone, roles, fuses, substrates, balance fuses,
     dependency graph, price feeds, withdraw manager, fees, whitelist, final roles, and the
     WHITELIST grants that let this vault deposit into its children).
  2. `access_manager_txs`: pack runs of vault-managed calls into AccessManager.multicall transactions, split so each
     stays inside the chain's per-transaction gas and signed-byte caps (`deploy/tx_limits.py`); `chunks` is the gas-only split.
  4. `adopt`: write the live state from the simulation, with the live hashes, then the normal
     verification reads the live chain.

Before the first chunk the clone preview is re-read on the live chain: if the factory moved since the
simulation, the addresses would differ and the batch is refused (re-run to simulate again).
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deploy.tx_limits import chain_tx_limits, signed_tx_size_bound, signed_tx_size_bound_len

ROOT = Path(__file__).resolve().parent.parent
HYPEREVM_CHAIN = 999
HYPEREVM_BIG_BLOCK_GAS = 30_000_000
BLOCK_FILL = 0.8          # keep each batch well under the block gas limit (7702 overhead, estimate drift)


@dataclass
class Simulation:
    calls: list[dict] = field(default_factory=list)       # {to, data, value, gas_used, label}
    authority: dict[str, str] = field(default_factory=dict)  # target (lower) -> its AccessManager, read on the fork
    state: dict[str, Any] = field(default_factory=dict)   # the fork run's state file
    actions: list[dict] = field(default_factory=list)     # the fork run's recorder actions
    log: str = ""


def anvil_binary() -> str:
    for c in (os.environ.get("ANVIL"), shutil.which("anvil"), str(Path.home() / ".foundry/bin/anvil")):
        if c and Path(c).exists():
            return c
    raise RuntimeError("--batch needs anvil (Foundry) to simulate the deployment; install Foundry or set ANVIL")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_rpc(url: str, timeout_s: float = 60) -> None:
    import urllib.request
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}).encode()
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            urllib.request.urlopen(urllib.request.Request(url, body, {"content-type": "application/json"}), timeout=3).read()
            return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"simulation fork at {url} did not start")


def simulate(strategy: Path, live_rpc: str, deployer: str, link_grants: list[str], log=print,
             resume_state: Path | None = None) -> Simulation:
    """Run the whole deployment of `strategy` on a fresh fork of `live_rpc` as `deployer`.

    With `resume_state` (a live state file whose vault already exists), the fork run starts from that
    state instead, so only the steps still missing are simulated and captured."""
    tmp = Path(tempfile.mkdtemp(prefix="fusion-batch-"))
    port = _free_port()
    fork = f"http://127.0.0.1:{port}"
    anvil = subprocess.Popen([anvil_binary(), "--fork-url", live_rpc, "--port", str(port), "--auto-impersonate",
                              "--gas-limit", "100000000", "--silent"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_rpc(fork)
        env = {**os.environ, "RPC_URL": fork, "DEPLOYER_ADDRESS": deployer,
               "DEPLOY_STATE_PATH": str(tmp / "state.json"), "DEPLOY_CAPTURE": str(tmp / "calls.jsonl"),
               "DEPLOY_LINK_GRANTS": json.dumps(link_grants)}
        if resume_state is not None:
            shutil.copy(resume_state, tmp / "state.json")
        env.pop("DEPLOYER_PRIVATE_KEY", None)
        log(f"[batch] simulating {strategy.name} on a fork of the live chain ({fork}) …")
        cmd = [sys.executable, "-m", "deploy", str(strategy), "--broadcast", "--signer", "impersonate", "--signer-linger", "0"]
        if resume_state is None:
            cmd.append("--force-restart")
        proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
        sim = Simulation(log=proc.stdout + proc.stderr)
        if proc.returncode != 0:
            tail = "\n".join(sim.log.strip().splitlines()[-15:])
            raise RuntimeError(f"the simulation on the fork failed; nothing was sent:\n{tail}")
        sim.calls = [json.loads(l) for l in (tmp / "calls.jsonl").read_text().splitlines() if l.strip()]
        sim.state = json.loads((tmp / "state.json").read_text())
        for to in {c["to"] for c in sim.calls}:
            a = _authority(fork, to)
            if a:
                sim.authority[to.lower()] = a
        run = tmp / "state.run.json"
        sim.actions = json.loads(run.read_text()).get("actions", []) if run.exists() else []
        log(f"[batch] simulation OK: {len(sim.calls)} calls, {sum(c['gas_used'] for c in sim.calls):,} gas")
        return sim
    finally:
        anvil.terminate()
        try:
            anvil.wait(10)
        except subprocess.TimeoutExpired:
            anvil.kill()
        shutil.rmtree(tmp, ignore_errors=True)


MAX_TX_GAS = 30_000_000   # Arbitrum caps one transaction at 32 M while reporting a ~1e15 block gas limit


def _authority(rpc: str, target: str) -> str | None:
    """`authority()` of an AccessManaged contract, or None."""
    import urllib.request
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": target, "data": "0xbf7e214f"}, "latest"]}).encode()
    try:
        res = json.loads(urllib.request.urlopen(urllib.request.Request(rpc, body, {"content-type": "application/json"}), timeout=10).read())
        r = res.get("result") or ""
        return "0x" + r[-40:] if len(r) >= 66 and int(r, 16) else None
    except Exception:
        return None


def batch_gas_limit(chain_id: int, latest_block_gas_limit: int) -> int:
    """Gas ceiling of one batch transaction. A chain with a row in `tx_limits` is bound by its per-transaction
    cap (EIP-7825 on mainnet), never by the block limit; HyperEVM uses its big block; any other chain keeps the
    block limit, never trusting a huge reported value (Arbitrum)."""
    if chain_id == HYPEREVM_CHAIN:
        return HYPEREVM_BIG_BLOCK_GAS
    row = chain_tx_limits(chain_id)
    if row:
        return min(int(latest_block_gas_limit), row.max_gas)
    return min(int(latest_block_gas_limit), MAX_TX_GAS)


@dataclass(frozen=True)
class BatchCaps:
    """What one packed transaction may use on a chain. `gas_budget` is the largest estimate whose signed
    gas limit (`int(estimate * gas_multiplier)`, what `Web3Context.build_transaction` sets) stays inside
    `max_gas`. `max_signed_tx_bytes` is None on a chain without a row."""
    chain_id: int | None
    max_gas: int
    gas_budget: int
    max_signed_tx_bytes: int | None
    gas_multiplier: float | None
    row: bool
    source: str


DEFAULT_GAS_MULTIPLIER = 1.25   # SDK default when execution.gas_multiplier is omitted (docs/03-strategy-json.md)


def positive_gas_multiplier(value) -> float:
    """A configured multiplier must be a number > 0. Zero would make the signed gas limit 0."""
    try:
        mult = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"execution.gas_multiplier must be a number > 0, got {value!r}") from exc
    if not mult > 0:
        raise RuntimeError(f"execution.gas_multiplier must be > 0, got {value!r}")
    return mult


def gas_multiplier_from_execution(execution) -> float:
    """The multiplier the signer applies, and therefore the one the batch must budget for.
    An omitted key is the SDK default, 1.25 — the same value `Web3Context` signs with. A present value
    that is not > 0 fails. This is the one resolver; the session stores the result on the recorder."""
    raw = execution.get("gas_multiplier") if isinstance(execution, dict) else None
    if raw is None:
        return DEFAULT_GAS_MULTIPLIER
    return positive_gas_multiplier(raw)


def require_gas_multiplier(value) -> float:
    """The multiplier the signer already resolved (`session.recorder.gas_multiplier`). None means the
    caller did not pass it — an omitted strategy key is not an error, the session has already defaulted
    it. Not > 0 fails."""
    if value is None:
        raise RuntimeError(
            "batch signing was not given the signer's gas_multiplier (session.recorder.gas_multiplier). "
            "An omitted execution.gas_multiplier is 1.25, the same default the signer uses.")
    return positive_gas_multiplier(value)


def _gas_budget(max_gas: int, gas_multiplier: float) -> int:
    """Largest estimate such that `int(estimate * gas_multiplier) <= max_gas` (the SDK's signed gas limit)."""
    mult = require_gas_multiplier(gas_multiplier)
    budget = int(max_gas / mult)
    while budget > 0 and int(budget * mult) > max_gas:
        budget -= 1
    if budget < 1:
        raise RuntimeError(f"execution.gas_multiplier {mult} leaves no gas budget under the {max_gas:,} per-transaction cap")
    return budget


def batch_caps(chain_id: int | None, gas_ceiling: int, log=None, gas_multiplier: float | None = None) -> BatchCaps:
    """The caps for `chain_id`. A chain with a row requires `gas_multiplier` (the value the signer will
    apply) and budgets `max_gas / gas_multiplier`. A chain without a row keeps the old split (gas only,
    `gas_ceiling * BLOCK_FILL`, no byte bound) and `log` is told so; `chain_id=None` is that legacy split
    without the message."""
    row = chain_tx_limits(chain_id) if chain_id is not None else None
    if row:
        mult = require_gas_multiplier(gas_multiplier)
        max_gas = min(int(gas_ceiling), row.max_gas)
        return BatchCaps(chain_id, max_gas, _gas_budget(max_gas, mult), row.max_signed_tx_bytes, mult, True, row.source)
    if chain_id is not None and log:
        log(f"[batch] chain {chain_id} has no per-chain transaction cap row (deploy/tx_limits.py): splitting by gas only at "
            f"{int(gas_ceiling * BLOCK_FILL):,} and not bounding signed bytes")
    return BatchCaps(chain_id, int(gas_ceiling), int(gas_ceiling * BLOCK_FILL), None, gas_multiplier, False,
                     "no per-chain row: block gas limit only")


def chunks(calls: list[dict], gas_limit: int) -> list[list[dict]]:
    """Split the calls, in order, into batches that each stay under `gas_limit * BLOCK_FILL`."""
    cap = int(gas_limit * BLOCK_FILL)
    out: list[list[dict]] = [[]]
    used = 0
    for c in calls:
        g = int(c.get("gas_used") or 0)
        if g > cap:
            raise RuntimeError(f"one call ({c.get('label')}) uses {g:,} gas, above {cap:,} for one block; it cannot be batched")
        if out[-1] and used + g > cap:
            out.append([])
            used = 0
        out[-1].append(c)
        used += g
    return [c for c in out if c]


def adopt(sim: Simulation, hashes_per_call: list[str], keep_steps: set[str] | None = None) -> dict:
    """The live state file content: the simulation's state with every step's hashes replaced by the
    live hash of the batch that carried its calls. Steps in `keep_steps` (already done live before a
    resumed batch) keep the hashes they had."""
    by_label: dict[str, list[str]] = {}
    for c, h in zip(sim.calls, hashes_per_call):
        by_label.setdefault(c.get("step") or "", []).append(h)
    state = json.loads(json.dumps(sim.state))
    for rec in state.get("completed_steps", []):
        if keep_steps and rec["step"] in keep_steps:
            continue
        hs = by_label.get(rec["step"])
        rec["tx_hashes"] = sorted(set(hs), key=hs.index) if hs else []
    return state


MULTICALL = "ac9650d8"      # multicall(bytes[])
EXECUTE = "1cff79cd"        # execute(address,bytes)


def _hexbytes(h: str) -> bytes:
    return bytes.fromhex(h[2:] if h.startswith("0x") else h)


def _pad32(n: int) -> int:
    return (n + 31) // 32 * 32


def _multicall_len(item_lens: list[int]) -> int:
    """Calldata length of `multicall(bytes[])` for entries of these lengths."""
    return 4 + 64 + sum(32 + 32 + _pad32(n) for n in item_lens)


def _execute_len(data_len: int) -> int:
    """Length of `execute(address,bytes)` calldata wrapping `data_len` bytes."""
    return 4 + 96 + _pad32(data_len)


def access_manager_txs(calls: list[dict], access_manager: str, managed: set[str], gas_limit: int,
                       chain_id: int | None = None, log=None, gas_multiplier: float | None = None) -> list[dict]:
    """Turn the simulated calls into transactions. Consecutive calls to the AccessManager or to a
    contract it manages become one `multicall`; any other call is its own transaction. Each transaction
    lists the simulated calls it carries (`calls`) and its `signed_bytes` (an upper bound).

    With a `chain_id` that has a row in `deploy/tx_limits.py`, no transaction exceeds the chain's gas
    budget (`max_gas / gas_multiplier`, so the signed limit stays inside the cap) or its signed-byte cap,
    and a single call above either cap raises `RuntimeError`. `gas_multiplier` is required for that row:
    missing or not > 0 fails the plan. Without a row (or without `chain_id`) the split is by
    `gas_limit * BLOCK_FILL` only."""
    from eth_abi import encode
    caps = batch_caps(chain_id, gas_limit, log, gas_multiplier=gas_multiplier)
    am = access_manager.lower()
    managed = {a.lower() for a in managed}
    txs: list[dict] = []
    group: list[dict] = []
    item_lens: list[int] = []

    def gas(c: dict) -> int:
        return int(c.get("gas_used") or 0)

    def check(c: dict, signed: int) -> None:
        if caps.row and gas(c) > caps.gas_budget:
            raise RuntimeError(f"chain {chain_id} allows {caps.max_gas:,} gas per transaction; with execution.gas_multiplier "
                               f"{caps.gas_multiplier} the batch budget is {caps.gas_budget:,} (the signed limit is "
                               f"int(estimate * gas_multiplier)); one call ({c.get('label')}) uses {gas(c):,} gas and cannot be batched. "
                               f"Sources: {caps.source}")
        if caps.max_signed_tx_bytes is not None and signed > caps.max_signed_tx_bytes:
            raise RuntimeError(f"chain {chain_id} allows {caps.max_signed_tx_bytes:,} signed bytes per transaction; one call "
                               f"({c.get('label')}) would be {signed:,} signed bytes and cannot be sent. Sources: {caps.source}")

    def flush():
        if not group:
            return
        items = []
        for c in group:
            data = _hexbytes(c["data"])
            items.append(data if c["to"].lower() == am else bytes.fromhex(EXECUTE) + encode(["address", "bytes"], [c["to"], data]))
        packed = bytes.fromhex(MULTICALL) + encode(["bytes[]"], [items])
        txs.append({"to": access_manager, "data": "0x" + packed.hex(), "value": "0x0",
                    "gas_used": sum(gas(c) for c in group), "calls": list(group), "signed_bytes": signed_tx_size_bound(packed),
                    "label": f"AccessManager.multicall · {len(group)} calls"})
        group.clear()
        item_lens.clear()

    for c in calls:
        to = c["to"].lower()
        data_len = len(_hexbytes(c["data"]))
        if to == am or to in managed:
            item_len = data_len if to == am else _execute_len(data_len)
            alone = signed_tx_size_bound_len(_multicall_len([item_len]))
            check(c, alone)
            if group and (sum(gas(g) for g in group) + gas(c) > caps.gas_budget or
                          (caps.max_signed_tx_bytes is not None
                           and signed_tx_size_bound_len(_multicall_len(item_lens + [item_len])) > caps.max_signed_tx_bytes)):
                flush()
            group.append(c)
            item_lens.append(item_len)
        else:
            flush()
            value = c.get("value") or 0
            signed = signed_tx_size_bound_len(data_len, int(value, 16) if isinstance(value, str) else int(value))
            check(c, signed)
            txs.append({**c, "calls": [c], "signed_bytes": signed})
    flush()
    return txs


def chunk_plan(txs: list[dict], caps: BatchCaps, chain_id: int | None = None) -> dict:
    """The chunks a reviewer signs, JSON-serialisable: the caps in force and, per transaction, its gas,
    signed bytes (an upper bound) and the simulated calls it carries."""
    return {"chain_id": chain_id, "max_gas": caps.max_gas, "gas_budget": caps.gas_budget,
            "gas_multiplier": caps.gas_multiplier, "max_signed_tx_bytes": caps.max_signed_tx_bytes,
            "per_chain_row": caps.row, "source": caps.source,
            "chunks": [{"to": t["to"], "label": t.get("label"), "gas_used": t["gas_used"], "signed_bytes": t["signed_bytes"],
                        "calls": [c.get("label") for c in t["calls"]]} for t in txs]}
