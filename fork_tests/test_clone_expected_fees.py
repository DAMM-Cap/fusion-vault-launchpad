"""Mainnet-fork proof that 01_clone pins fees through cloneWithExpectedFees and
classifies every send/receipt failure correctly.

Not part of the default unit run. From the repo root, with an archive Ethereum
RPC in the environment (never commit the URL):

    RUN_FORK_TESTS=1 ETH_RPC_URL=<mainnet archive RPC> \
        .venv/bin/python -m pytest fork_tests/test_clone_expected_fees.py -q

The fork is anvil (see fork_tests/conftest.py). Nothing is broadcast to mainnet.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

from fork_tests.conftest import (
    ANVIL_KEY,
    FACTORY,
    PACKAGE_1,
    V10_BLOCK,
    WETH,
    AnvilFork,
)


def _call(w3, to: str, signature: str, arg_types: list[str] | None = None, args: list | None = None) -> bytes:
    data = function_signature_to_4byte_selector(signature)
    if arg_types:
        data += abi_encode(arg_types, args or [])
    return w3.eth.call({"to": to, "data": data})


def _uint(w3, to: str, signature: str) -> int:
    (value,) = abi_decode(["uint256"], _call(w3, to, signature))
    return value


def _address(w3, to: str, signature: str) -> str:
    (value,) = abi_decode(["address"], _call(w3, to, signature))
    return Web3.to_checksum_address(value)


def _applied_package(w3, sender: str, index: int) -> dict:
    raw = _call(
        w3, FACTORY, "getBusinessClientFeePackages(address)", ["address"], [sender],
    )
    packages, is_custom = abi_decode(["(uint256,uint256,address)[]", "bool"], raw)
    if index >= len(packages):
        raise AssertionError(f"package index {index} missing; factory returned {len(packages)}")
    management, performance, recipient = packages[index]
    return {
        "management_fee": management,
        "performance_fee": performance,
        "fee_recipient": Web3.to_checksum_address(recipient),
        "is_custom": is_custom,
    }


def _session(fork: AnvilFork):
    from ipor_fusion.core.context import Web3Context
    from ipor_fusion.core.fusion_factory import FusionFactory
    from deploy.plan import RunRecorder
    from deploy.sdk_session import Session, _install_monotonic_nonce, _install_target_guard

    ctx = Web3Context.from_url(fork.url, private_key=ANVIL_KEY, gas_multiplier=1.25)
    _install_monotonic_nonce(ctx)
    _install_target_guard(ctx)
    signer = ctx.signer
    assert signer is not None
    return Session(
        ctx=ctx,
        factory=FusionFactory(FACTORY),
        signer=signer,
        rpc_url=fork.url,
        rpc_source="anvil fork",
        broadcast=True,
        recorder=RunRecorder(
            strategy="clone-expected-fees",
            config_hash="fork",
            mode="broadcast",
            chain_id=int(ctx.web3.eth.chain_id),
            rpc_source="anvil fork",
            signer=str(signer),
            gas_multiplier=1.25,
            context="mainnet-ethereum-fusion",
        ),
        client_version=str(ctx.web3.client_version),
        is_local_node=True,
    )


def _cfg(expected: dict | None):
    from deploy.config import StrategyConfig

    vault = {
        "name": "Expected Fees",
        "symbol": "xFEE",
        "underlying": WETH,
        "redemption_delay_seconds": 0,
        "dao_fee_package_index": 1,
        "deployer_temporary_owner": True,
    }
    if expected is not None:
        vault["expected_dao_fee_package"] = expected
    return StrategyConfig(
        raw={"meta": {"name": "clone-expected-fees"}, "vault": vault, "roles": {"grants": []}},
        path=Path("fork-clone-expected-fees.json"),
    )


def _run(session, expected: dict | None, state):
    from deploy.steps.s01_clone import run

    return run(_cfg(expected), None, session, None, state, True)


def _clone(session, expected: dict | None):
    from deploy.state import DeployState

    state = DeployState(config_hash="fork")
    addrs = _run(session, expected, state)
    return addrs, state


def _applied_expectation(session) -> dict:
    applied = _applied_package(session.ctx.web3, session.signer, 1)
    assert applied["is_custom"] is False
    return {key: applied[key] for key in ("management_fee", "performance_fee", "fee_recipient")}


def _mismatch_data() -> str:
    from deploy.clone_fees import DAO_FEE_PACKAGE_MISMATCH_SELECTOR

    payload = DAO_FEE_PACKAGE_MISMATCH_SELECTOR + abi_encode(
        ["uint256", "(uint256,uint256,address)", "(uint256,uint256,address)"],
        [1, (31, 200, PACKAGE_1[2]), (30, 200, PACKAGE_1[2])],
    )
    return "0x" + payload.hex()


def test_expected_package_clones_and_pins_fees(mainnet_fork):
    session = _session(mainnet_fork)
    w3 = session.ctx.web3
    assert _uint(w3, FACTORY, "getFusionFactoryVersion()") == 11
    expected = _applied_expectation(session)
    assert (
        expected["management_fee"],
        expected["performance_fee"],
        expected["fee_recipient"],
    ) == PACKAGE_1
    addrs, state = _clone(session, expected)

    tx_hash = state.completed_steps[-1].tx_hashes[0]
    tx = w3.eth.get_transaction(tx_hash)
    selector = bytes(tx["input"])[:4]
    assert selector.hex() == "bd90823e", (
        f"clone tx selector 0x{selector.hex()} is not cloneWithExpectedFees (0xbd90823e); "
        "vault.expected_dao_fee_package was ignored and plain clone was sent"
    )
    action = session.recorder.actions[-1]
    assert action.function == "cloneWithExpectedFees(...)"
    assert action.args["expected_management_fee"] == "30"
    assert action.args["expected_fee_recipient"] == PACKAGE_1[2]

    from deploy.clone_fees import decode_clone_with_expected_fees

    decoded = decode_clone_with_expected_fees(bytes(tx["input"]))
    assert decoded["dao_fee_package_index"] == 1
    assert decoded["management_fee"] == 30
    assert decoded["performance_fee"] == 200
    assert decoded["fee_recipient"] == PACKAGE_1[2]
    assert decoded["underlying_token"] == WETH
    assert decoded["owner"] == session.signer

    # The recorded addresses come from the mined receipt, not the preview.
    assert state.fusion_instance == addrs
    fee_manager = addrs["fee_manager"]
    assert _uint(w3, fee_manager, "getTotalManagementFee()") == 30
    assert _uint(w3, fee_manager, "getTotalPerformanceFee()") == 200
    assert _address(w3, fee_manager, "getIporDaoFeeRecipientAddress()") == PACKAGE_1[2]
    assert w3.eth.get_code(addrs["plasma_vault"]) not in (b"", b"0x")


def test_fee_mismatch_reverts_and_sends_nothing(mainnet_fork):
    session = _session(mainnet_fork)
    w3 = session.ctx.web3
    applied = _applied_package(w3, session.signer, 1)
    wrong = {
        "management_fee": applied["management_fee"] + 1,
        "performance_fee": applied["performance_fee"],
        "fee_recipient": applied["fee_recipient"],
    }
    from deploy.state import DeployState

    state = DeployState(config_hash="mismatch")
    nonce = w3.eth.get_transaction_count(session.signer)
    # The preview eth_call reverts before anything is signed, so nothing is sent.
    with pytest.raises(RuntimeError, match="DaoFeePackageMismatch") as caught:
        _run(session, wrong, state)
    message = str(caught.value)
    assert "expected management=31" in message
    assert "on-chain management=30" in message
    assert "Nothing was sent." in message
    assert w3.eth.get_transaction_count(session.signer) == nonce
    assert state.fusion_instance is None
    assert not state.has_step("01_clone")


def test_omitted_expectation_uses_plain_clone(mainnet_fork):
    session = _session(mainnet_fork)
    w3 = session.ctx.web3
    addrs, state = _clone(session, None)
    tx = w3.eth.get_transaction(state.completed_steps[-1].tx_hashes[0])
    selector = bytes(tx["input"])[:4]
    assert selector.hex() == "8697b10a", (
        f"omitted expected_dao_fee_package must keep plain clone (0x8697b10a), got 0x{selector.hex()}"
    )
    assert session.recorder.actions[-1].function == "clone(...)"
    assert "expected_management_fee" not in session.recorder.actions[-1].args
    assert state.fusion_instance == addrs
    assert _uint(w3, addrs["fee_manager"], "getTotalManagementFee()") == 30
    assert _address(w3, addrs["fee_manager"], "getIporDaoFeeRecipientAddress()") == PACKAGE_1[2]


def test_estimate_revert_in_send_is_would_revert_not_sent(mainnet_fork, monkeypatch):
    """The preview passes but the gas estimate inside send() reverts (the package
    changed between preview and inclusion): the step says the clone would revert and
    was not sent, and no transaction is posted."""
    from web3.exceptions import ContractLogicError

    session = _session(mainnet_fork)
    w3 = session.ctx.web3
    expected = _applied_expectation(session)
    nonce = w3.eth.get_transaction_count(session.signer)

    def _raise(*_args, **_kwargs):
        raise ContractLogicError("execution reverted", data=_mismatch_data())

    monkeypatch.setattr(session.ctx, "_estimate_gas", _raise)
    from deploy.state import DeployState

    state = DeployState(config_hash="estimate-revert")
    with pytest.raises(RuntimeError, match="would revert, not sent") as caught:
        _run(session, expected, state)
    message = str(caught.value)
    assert "DaoFeePackageMismatch" in message
    assert "not recorded" not in message
    assert "Nothing was sent." not in message
    assert w3.eth.get_transaction_count(session.signer) == nonce
    assert state.fusion_instance is None
    assert not state.has_step("01_clone")


def test_receipt_timeout_is_outcome_unknown_not_a_revert(mainnet_fork, monkeypatch):
    """A posted clone whose receipt wait times out is outcome-unknown: it may still
    land, so it is never called reverted and nothing is recorded."""
    from web3.exceptions import TimeExhausted

    session = _session(mainnet_fork)
    w3 = session.ctx.web3
    expected = _applied_expectation(session)

    def _timeout(tx_hash, *_args, **_kwargs):
        raise TimeExhausted(f"receipt for {tx_hash} not found in time")

    monkeypatch.setattr(w3.eth, "wait_for_transaction_receipt", _timeout)
    from deploy.state import DeployState

    state = DeployState(config_hash="outcome-unknown")
    with pytest.raises(RuntimeError, match="outcome is unknown") as caught:
        _run(session, expected, state)
    message = str(caught.value)
    assert "look up" in message
    assert "before rerunning" in message
    assert "reverted" not in message
    assert "not recorded" not in message
    assert "Nothing was sent." not in message
    # The transaction was posted (its nonce was consumed), so the vault may exist;
    # the step must not record it, since its outcome is unknown.
    assert state.fusion_instance is None
    assert not state.has_step("01_clone")


def test_browser_style_timeout_is_outcome_unknown_even_after_posting(mainnet_fork, monkeypatch):
    """Mirrors deploy/browser_signer.browser_send: the send posts the clone and then
    waits for the receipt itself, so a timeout raises web3's raw TimeExhausted (no SDK
    TransactionTimeout wrapper). The posted clone may land, so it is outcome-unknown and
    nothing is recorded — the tx hash in the exception must never be read as revert data."""
    from web3.exceptions import TimeExhausted

    session = _session(mainnet_fork)
    w3 = session.ctx.web3
    expected = _applied_expectation(session)
    # A fresh, unpatched web3: the session's web3 has a monotonic-nonce guard whose
    # count can run ahead of the chain, which would queue the manual post instead of
    # mining it. Read the true chain nonce and the receipt through this one.
    raw_w3 = Web3(Web3.HTTPProvider(mainnet_fork.url))
    posted: list[str] = []

    def _browser_send(to, data, *, nonce=None):
        # Sign and post through the fresh web3: the session web3's target guard
        # intercepts a raw post, and its nonce guard can queue it. This mirrors
        # browser_send, which posts and then waits for the receipt itself.
        built = session.ctx.build_transaction(
            to, data, nonce=raw_w3.eth.get_transaction_count(session.signer)
        )
        signed = raw_w3.eth.account.sign_transaction(built, session.ctx._private_key)
        raw_w3.eth.send_raw_transaction(signed.raw_transaction)
        tx_hash = signed.hash.hex()
        if not tx_hash.startswith("0x"):
            tx_hash = "0x" + tx_hash
        posted.append(tx_hash)
        raise TimeExhausted(f"Transaction {tx_hash} is not in the chain after 600 seconds")

    monkeypatch.setattr(session.ctx, "send", _browser_send)
    from deploy.state import DeployState

    state = DeployState(config_hash="browser-timeout")
    with pytest.raises(RuntimeError, match="outcome is unknown") as caught:
        _run(session, expected, state)
    message = str(caught.value)
    assert posted[0] in message
    assert "would revert" not in message
    assert "reverted" not in message
    assert "not recorded" not in message
    assert "before rerunning" in message
    # The clone was actually posted and mined on the fork, yet nothing is recorded,
    # because a raw TimeExhausted means the outcome is unknown, not a revert.
    assert raw_w3.eth.wait_for_transaction_receipt(posted[0], timeout=30)["status"] == 1
    assert state.fusion_instance is None
    assert not state.has_step("01_clone")


def test_receipt_address_mismatch_records_mined_and_fails_loudly(mainnet_fork, monkeypatch):
    """When the mined receipt holds different addresses than the preview, the step
    records the mined addresses (the vault exists) and then fails loudly."""
    session = _session(mainnet_fork)
    different = Web3.to_checksum_address("0x" + "ab" * 20)
    original = session.factory.decode_clone_receipt

    def _tampered(receipt):
        return dataclasses.replace(original(receipt), plasma_vault=different)

    monkeypatch.setattr(session.factory, "decode_clone_receipt", _tampered)
    expected = _applied_expectation(session)
    from deploy.state import DeployState

    state = DeployState(config_hash="receipt-mismatch")
    with pytest.raises(RuntimeError, match="do not re-clone") as caught:
        _run(session, expected, state)
    assert "plasma_vault" in str(caught.value)
    # The mined (tampered) address was recorded so a resume cannot re-clone.
    assert state.has_step("01_clone")
    assert state.fusion_instance is not None
    assert state.fusion_instance["plasma_vault"] == different


def test_receipt_undecodable_records_nothing(mainnet_fork, monkeypatch):
    """A clone that lands but whose receipt cannot be decoded fails loudly and
    records nothing: a human must look up the transaction before rerunning."""
    session = _session(mainnet_fork)

    def _undecodable(receipt):
        raise ValueError("duplicate FusionInstanceCreated events")

    monkeypatch.setattr(session.factory, "decode_clone_receipt", _undecodable)
    expected = _applied_expectation(session)
    from deploy.state import DeployState

    state = DeployState(config_hash="receipt-undecodable")
    with pytest.raises(RuntimeError, match="could not be decoded") as caught:
        _run(session, expected, state)
    assert "before rerunning" in str(caught.value)
    assert state.fusion_instance is None
    assert not state.has_step("01_clone")


def test_factory_without_the_selector_fails_before_sending(anvil_fork):
    fork = anvil_fork(block=V10_BLOCK)
    session = _session(fork)
    w3 = session.ctx.web3
    assert _uint(w3, FACTORY, "getFusionFactoryVersion()") == 10
    from deploy.state import DeployState

    state = DeployState(config_hash="v10")
    nonce = w3.eth.get_transaction_count(session.signer)
    expected = {
        "management_fee": PACKAGE_1[0],
        "performance_fee": PACKAGE_1[1],
        "fee_recipient": PACKAGE_1[2],
    }
    with pytest.raises(RuntimeError, match="does not expose cloneWithExpectedFees") as caught:
        _run(session, expected, state)
    message = str(caught.value)
    assert "bd90823e" in message
    assert "Nothing was sent." in message
    assert w3.eth.get_transaction_count(session.signer) == nonce
    assert state.fusion_instance is None
    assert not state.has_step("01_clone")
