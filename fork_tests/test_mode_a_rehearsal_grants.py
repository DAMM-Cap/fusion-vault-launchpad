"""Mode A handoff regressions that need a mainnet fork.

Not part of the default unit run. From the repo root, with an archive Ethereum
RPC in the environment (never commit the URL):

    RUN_FORK_TESTS=1 ETH_RPC_URL=<mainnet archive RPC> \
        .venv/bin/python -m pytest fork_tests/test_mode_a_rehearsal_grants.py -q

The fork is anvil (see fork_tests/conftest.py). Nothing is broadcast to mainnet.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from eth_account import Account
from web3 import Web3

from deploy.handoff import handoff_problems
from deploy.plan import RunRecorder
from deploy.rehearsal import RehearsalError, rehearse
from deploy.role_helpers import has_role_raw
from deploy.roles import resolve_role_id
from deploy.state import DeployState
from deploy.steps import s13_mode_a_handoff as handoff_step
from fork_tests.conftest import ANVIL_KEY, FACTORY, WETH, AnvilFork
from ipor_fusion.core.access import AccessManager
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.fusion_factory import FusionFactory

ROOT = Path(__file__).resolve().parent.parent
DEPLOYER = Web3.to_checksum_address(Account.from_key(ANVIL_KEY).address)
REHEARSAL_ROLES = ("ALPHA_ROLE", "WHITELIST_ROLE", "UPDATE_MARKETS_BALANCES_ROLE")


def _web3(fork: AnvilFork) -> Web3:
    return Web3(Web3.HTTPProvider(fork.url, request_kwargs={"timeout": 120}))


def _session(w3: Web3):
    ctx = Web3Context(w3, 1, private_key=ANVIL_KEY)
    return SimpleNamespace(
        signer=DEPLOYER,
        ctx=ctx,
        options={},
        client_version=str(w3.client_version),
        recorder=RunRecorder(
            strategy="mode-a-rehearsal",
            config_hash="fork",
            mode="broadcast",
            chain_id=1,
            rpc_source="anvil",
            signer=DEPLOYER,
            gas_multiplier=1.25,
            context="mainnet-ethereum-fusion",
        ),
    )


def _cfg(owner: str, atomist: str, *, atomist_delay: int) -> SimpleNamespace:
    return SimpleNamespace(raw={
        "vault": {
            "deployer_temporary_owner": True,
            "initial_owner_override": owner,
            "underlying": WETH,
        },
        "roles": {
            "execution_delay_seconds": 0,
            "minimal_execution_delays": [],
            "grants": [
                {"role": "OWNER_ROLE", "account": owner, "execution_delay_seconds": 0},
                {"role": "ATOMIST_ROLE", "account": atomist, "execution_delay_seconds": atomist_delay},
                {"role": "ALPHA_ROLE", "account": owner, "execution_delay_seconds": 0},
            ],
        },
        "balance_fuses": [],
        "rehearsal": {},
    })


def _clone_and_hand_off(w3: Web3, session, atomist: str, *, atomist_delay: int) -> dict:
    """Clone a vault, leave the deployer as ATOMIST, then run the Mode A handoff."""
    cfg = _cfg(atomist, atomist, atomist_delay=atomist_delay)
    assert handoff_problems(cfg.raw, DEPLOYER) == []
    receipt = FusionFactory(FACTORY).clone("Mode A Rehearsal", "maR", WETH, 1, DEPLOYER, 1).send(session.ctx)
    inst = FusionFactory(FACTORY).decode_clone_receipt(receipt)
    vault = Web3.to_checksum_address(inst.plasma_vault)
    am = Web3.to_checksum_address(inst.access_manager)
    AccessManager(am).grant_role(resolve_role_id("ATOMIST_ROLE"), DEPLOYER, 0).send(session.ctx)
    instance = {"plasma_vault": vault, "access_manager": am}
    handoff_step.run(
        cfg, None, session, instance, DeployState(config_hash="fork", fusion_instance=instance), True,
    )
    assert not has_role_raw(w3, am, resolve_role_id("ATOMIST_ROLE"), DEPLOYER)
    assert has_role_raw(w3, am, resolve_role_id("ATOMIST_ROLE"), atomist)
    return {"cfg": cfg, "instance": instance, "am": am}


def _assert_rehearsal_roles(w3: Web3, am: str) -> None:
    missing = [
        role for role in REHEARSAL_ROLES
        if not has_role_raw(w3, am, resolve_role_id(role), DEPLOYER)
    ]
    assert not missing, f"deployer is missing {missing} after the rehearsal grant"


def test_rehearse_after_mode_a_handoff_grants_as_the_appointed_atomist(mainnet_fork: AnvilFork, tmp_path: Path):
    """The reproduced failure: after the handoff the deployer no longer holds
    ATOMIST, so grantRole from the deployer reverts AccessManagerUnauthorizedAccount.
    rehearse() must sign those grants as the appointed holder and then continue.
    """
    w3 = _web3(mainnet_fork)
    atomist = Web3.to_checksum_address(w3.eth.accounts[1])
    session = _session(w3)
    handed = _clone_and_hand_off(w3, session, atomist, atomist_delay=0)
    # No token holder on purpose: the grant is the first chain write. A revert
    # there surfaces as ContractLogicError, not this missing-holder error.
    with pytest.raises(RehearsalError, match="token_holder"):
        rehearse(handed["cfg"], None, session, handed["instance"], tmp_path / "state.json")
    _assert_rehearsal_roles(w3, handed["am"])


def test_rehearse_schedules_a_delayed_atomist_grant(mainnet_fork: AnvilFork, tmp_path: Path):
    """A hardened ATOMIST delay makes an immediate grantRole revert
    AccessManagerNotScheduled. The rehearsal schedules, waits, then sends.
    """
    w3 = _web3(mainnet_fork)
    atomist = Web3.to_checksum_address(w3.eth.accounts[2])
    session = _session(w3)
    handed = _clone_and_hand_off(w3, session, atomist, atomist_delay=120)
    with pytest.raises(RehearsalError, match="token_holder"):
        rehearse(handed["cfg"], None, session, handed["instance"], tmp_path / "state.json")
    _assert_rehearsal_roles(w3, handed["am"])


def _strategy(tmp_path: Path, *, guardian: str) -> Path:
    raw = json.loads((ROOT / "strategies/example-usdc-aave-base.json").read_text())
    owner = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
    raw["meta"]["name"] = "mode-a-preflight"
    raw["chain"] = {"id": 1, "context": "mainnet-ethereum-fusion"}
    raw["vault"]["deployer_temporary_owner"] = True
    raw["vault"]["initial_owner_override"] = owner
    raw["execution"]["state_file"] = str(tmp_path / "state.json")
    raw["execution"]["fork_chain_id_allowlist"] = [1, 31337]
    for grant in raw["roles"]["grants"]:
        if grant["role"] == "GUARDIAN_ROLE":
            grant["account"] = guardian
        elif grant["role"] != "WHITELIST_ROLE":
            grant["account"] = owner
    path = tmp_path / "strategy.json"
    path.write_text(json.dumps(raw))
    return path


def _run_cli(fork: AnvilFork, strategy: Path, *, broadcast: bool) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["RPC_URL"] = fork.url
    env["DEPLOYER_PRIVATE_KEY"] = ANVIL_KEY
    cmd = [sys.executable, "-m", "deploy", str(strategy)]
    if broadcast:
        cmd.append("--broadcast")
    return subprocess.run(
        cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=180,
    )


def test_cli_refuses_a_deployer_named_grant_before_any_transaction(mainnet_fork: AnvilFork, tmp_path: Path):
    w3 = _web3(mainnet_fork)
    nonce = w3.eth.get_transaction_count(DEPLOYER)
    # WHITELIST stays with the deployer (step 10 owns it). GUARDIAN is a grant
    # the handoff sends, so naming the deployer must stop the run first.
    proc = _run_cli(mainnet_fork, _strategy(tmp_path, guardian=DEPLOYER), broadcast=True)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "before any transaction" in proc.stderr + proc.stdout
    assert "GUARDIAN_ROLE" in proc.stderr + proc.stdout
    assert w3.eth.get_transaction_count(DEPLOYER) == nonce


def test_cli_allows_a_whitelist_grant_to_the_deployer(mainnet_fork: AnvilFork, tmp_path: Path):
    """The example strategies grant WHITELIST_ROLE to the anvil deployer. That
    must not be treated as a handoff refusal: step 10 grants it and the handoff
    renounces it. A dry-run may fail later; it must not refuse before sending.
    """
    other = "0x3C44CdDdB6a900fa2b585dd299e03d18d4beD2e2"
    proc = _run_cli(mainnet_fork, _strategy(tmp_path, guardian=other), broadcast=False)
    output = proc.stderr + proc.stdout
    assert "names the deployer" not in output
    assert "Mode A handoff refused before any transaction" not in output
