"""Shared anvil fork harness for the fork_tests/ suite.

Not collected unless ``RUN_FORK_TESTS=1``, including by ``pytest .``. The default
``pytest`` run never sees this directory (``testpaths = tests``). A skip marker is
too late: collection would already have imported the module. Every fork test
needs an archive RPC in ``ETH_RPC_URL`` (never commit the URL). From the repo root:

    RUN_FORK_TESTS=1 ETH_RPC_URL=<mainnet archive RPC> \
        .venv/bin/python -m pytest fork_tests/ -q

One shared anvil per module runs through `mainnet_fork`, pinned to a block that
was read on-chain as FusionFactory v11. Siblings that need a different block or
chain (a v10 fork, a Base fork) use the `anvil_fork` factory, which forks the tip
of whatever RPC it is given and tears the node down when the test ends.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from web3 import Web3

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Public anvil default account #0. The factory holds no business-client package
# for it, so a clone falls back to the global DAO packages. Never holds real funds.
ANVIL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
# Read on-chain 2026-12-05: getFusionFactoryVersion() == 11 and global package 1 is
# (30, 200, 0xF6a9...5569). Pinning the fork here keeps the fee assertions deterministic.
PINNED_MAINNET_BLOCK = 26_565_461
# Last block observed on the v10 implementation (read 2026-12-05): version() == 10
# and selector 0xbd90823e absent from 0xCDc4429CC74B0878c7Cb47685c01D21c8bAc0A1F.
V10_BLOCK = 26_539_598
# Global package 1 on the pinned block. The success test still clones whatever the
# factory applies for this sender; this pin only documents the expected values.
PACKAGE_1 = (30, 200, "0xF6a9bd8F6DC537675D499Ac1CA14f2c55d8b5569")


def _factory() -> str:
    snap = json.loads((ROOT / "contexts/ipor-abi/mainnet-ethereum-fusion.json").read_text())
    return Web3.to_checksum_address(snap["addresses"]["IporFusionFactoryProxy"])


FACTORY = _factory()


@dataclass(frozen=True)
class AnvilFork:
    """A running anvil fork: its RPC URL and the chain id it reports."""

    url: str
    chain_id: int


def pytest_ignore_collect(collection_path, config):
    """Do not import fork tests unless RUN_FORK_TESTS=1.

    Only parent conftests are consulted for a path, so this hook drops the test
    modules in this directory before they are imported. The directory itself is
    not ignored (a directory cannot ignore itself), which is what loads this file.
    """
    if os.environ.get("RUN_FORK_TESTS") == "1":
        return None
    name = collection_path.name
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    return None


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)


def _start_anvil(
    fork_url: str, *, block: int | None, expected_chain_id: int
) -> tuple[subprocess.Popen, AnvilFork]:
    """Launch anvil forking `fork_url` and wait until it answers with the expected
    chain id. No `--chain-id` is passed, so the fork inherits the source chain's id;
    a mismatch means the RPC is for the wrong chain and we fail loudly, URL redacted."""
    port = _free_port()
    cmd = [
        "anvil",
        "--fork-url", fork_url,
        "--port", str(port),
        "--host", "127.0.0.1",
        "--gas-limit", "30000000",
    ]
    if block is not None:
        cmd.extend(["--fork-block-number", str(block)])
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 120
    last = "not started"
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"anvil exited {proc.returncode} before the fork was ready")
        try:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 2}))
            if w3.is_connected():
                chain_id = int(w3.eth.chain_id)
                if chain_id != expected_chain_id:
                    _stop(proc)
                    raise RuntimeError(
                        f"anvil forked chain id {chain_id}, expected {expected_chain_id}; "
                        "the ETH_RPC_URL points at the wrong chain"
                    )
                return proc, AnvilFork(url=url, chain_id=chain_id)
        except RuntimeError:
            raise
        except Exception as exc:
            last = type(exc).__name__
        time.sleep(0.25)
    _stop(proc)
    raise RuntimeError(f"anvil fork was not ready within 120s ({last})")


def _require_fork_url() -> str:
    url = os.environ.get("ETH_RPC_URL")
    if not url:
        pytest.skip("ETH_RPC_URL (an archive RPC) is required for the fork tests")
    return url


@pytest.fixture(scope="module")
def mainnet_fork() -> AnvilFork:
    """One anvil mainnet fork per module, pinned to a known FusionFactory v11 block."""
    proc, fork = _start_anvil(
        _require_fork_url(), block=PINNED_MAINNET_BLOCK, expected_chain_id=1
    )
    try:
        yield fork
    finally:
        _stop(proc)


@pytest.fixture
def anvil_fork():
    """Factory for a dedicated fork at an arbitrary block/chain, torn down after the test.

    `launch(block=..., chain_id=..., fork_url=...)` defaults to the tip of ETH_RPC_URL
    on chain 1; pass `fork_url` (e.g. a Base RPC) with its `chain_id` to fork another chain.
    """
    procs: list[subprocess.Popen] = []

    def launch(*, block: int | None = None, chain_id: int = 1, fork_url: str | None = None) -> AnvilFork:
        proc, fork = _start_anvil(
            fork_url or _require_fork_url(), block=block, expected_chain_id=chain_id
        )
        procs.append(proc)
        return fork

    try:
        yield launch
    finally:
        for proc in procs:
            _stop(proc)
