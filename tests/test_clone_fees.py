"""Calldata and decision logic for cloneWithExpectedFees. No chain, no SDK."""
import pytest
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector

from deploy.clone_fees import (
    CLONE_WITH_EXPECTED_FEES_SELECTOR,
    DAO_FEE_PACKAGE_MISMATCH_SELECTOR,
    ExpectedDaoFeePackage,
    clone_with_expected_fees_failure,
    decode_clone_with_expected_fees,
    describe_dao_fee_mismatch,
    instance_addrs,
    receipt_mismatch,
    receipt_mismatch_message,
    encode_clone_with_expected_fees,
    implementation_from_slot,
    missing_selector_message,
    parse_expected_dao_fee_package,
    selector_check,
)

# Independent of the module's constants: cast calldata for this signature
# starts with the same selector (checked 2026-12-05).
_SIG = "cloneWithExpectedFees(string,string,address,uint256,address,uint256,(uint256,uint256,address))"
_TYPES = ["string", "string", "address", "uint256", "address", "uint256", "(uint256,uint256,address)"]
_WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
_OWNER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
_RECIPIENT = "0xF6a9bd8F6DC537675D499Ac1CA14f2c55d8b5569"
_FACTORY = "0xcd05909C4A1F8E501e4ED554cEF4Ed5E48D9b852"
_IMPL = "0x26Fe8626eC49FEFEd671d9B99673Fe888F86e5D6"


def _package(**overrides) -> dict:
    raw = {
        "management_fee": 30,
        "performance_fee": 200,
        "fee_recipient": _RECIPIENT,
    }
    raw.update(overrides)
    return raw


def _expected() -> ExpectedDaoFeePackage:
    parsed = parse_expected_dao_fee_package({"expected_dao_fee_package": _package()})
    assert parsed is not None
    return parsed


def _encode() -> bytes:
    return encode_clone_with_expected_fees(
        asset_name="T",
        asset_symbol="T",
        underlying_token=_WETH,
        redemption_delay_seconds=0,
        owner=_OWNER,
        dao_fee_package_index=1,
        expected=_expected(),
    )


def test_selector_is_the_v11_entry_point():
    assert CLONE_WITH_EXPECTED_FEES_SELECTOR == bytes.fromhex("bd90823e")
    assert function_signature_to_4byte_selector(_SIG) == bytes.fromhex("bd90823e")
    assert DAO_FEE_PACKAGE_MISMATCH_SELECTOR == bytes.fromhex("3fea9c06")


def test_calldata_matches_an_independent_abi_encoding():
    expected = function_signature_to_4byte_selector(_SIG) + abi_encode(
        _TYPES,
        ["T", "T", _WETH, 0, _OWNER, 1, (30, 200, _RECIPIENT)],
    )
    assert _encode() == expected
    decoded = decode_clone_with_expected_fees(_encode())
    assert decoded == {
        "asset_name": "T",
        "asset_symbol": "T",
        "underlying_token": _WETH,
        "redemption_delay_seconds": 0,
        "owner": _OWNER,
        "dao_fee_package_index": 1,
        "management_fee": 30,
        "performance_fee": 200,
        "fee_recipient": _RECIPIENT,
    }
    # The fee tuple is in the payload, not dropped in favour of the 6-arg clone.
    head = abi_decode(_TYPES, _encode()[4:])
    assert head[6] == (30, 200, _RECIPIENT.lower())


def test_decode_rejects_plain_clone_selector():
    plain = function_signature_to_4byte_selector(
        "clone(string,string,address,uint256,address,uint256)"
    )
    with pytest.raises(ValueError, match="not cloneWithExpectedFees"):
        decode_clone_with_expected_fees(plain + b"\x00" * 32)


def test_absent_expectation_means_plain_clone():
    assert parse_expected_dao_fee_package({}) is None
    assert parse_expected_dao_fee_package({"expected_dao_fee_package": None}) is None


def test_package_is_checksummed_and_complete():
    parsed = parse_expected_dao_fee_package(
        {"expected_dao_fee_package": _package(fee_recipient=_RECIPIENT.lower())}
    )
    assert parsed == ExpectedDaoFeePackage(30, 200, _RECIPIENT)


@pytest.mark.parametrize(
    "raw, match",
    [
        ("nope", "must be an object"),
        ({"management_fee": 30}, "missing"),
        ({**_package(), "managementFee": 30}, "unknown fields"),
        (_package(management_fee=True), "non-negative integer"),
        (_package(management_fee=-1), "non-negative integer"),
        (_package(performance_fee=1.5), "non-negative integer"),
        (_package(fee_recipient="0x" + "00" * 20), "zero address"),
        (_package(fee_recipient="0x1234"), "20-byte"),
    ],
)
def test_malformed_package_is_rejected(raw, match):
    with pytest.raises(ValueError, match=match):
        parse_expected_dao_fee_package({"expected_dao_fee_package": raw})


def test_selector_check_requires_the_implementation_on_a_uups_proxy():
    slot = b"\x00" * 12 + bytes.fromhex(_IMPL[2:])
    proxy = b"\x36\x3d\x3d"  # a proxy dispatcher, no clone selector
    assert selector_check(proxy, slot, b"\x63" + CLONE_WITH_EXPECTED_FEES_SELECTOR).exposed
    absent = selector_check(proxy, slot, b"\x63" + bytes.fromhex("8697b10a"))
    assert not absent.exposed
    assert absent.implementation == _IMPL
    # Non-proxy: the selector in the address's own code is enough.
    assert selector_check(CLONE_WITH_EXPECTED_FEES_SELECTOR, b"\x00" * 32, None).exposed
    assert implementation_from_slot(b"\x00" * 32) is None
    assert implementation_from_slot(b"\x01" + b"\x00" * 31) is None


def test_missing_selector_message_names_the_factory_and_the_function():
    text = missing_selector_message(_FACTORY, implementation=_IMPL)
    assert "does not expose cloneWithExpectedFees" in text
    assert "bd90823e" in text
    assert _FACTORY in text
    assert _IMPL in text
    assert "plain clone" in text
    no_impl = missing_selector_message(_FACTORY, implementation=None)
    assert "no EIP-1967 implementation" in no_impl


def test_mismatch_payload_names_both_packages():
    payload = DAO_FEE_PACKAGE_MISMATCH_SELECTOR + abi_encode(
        ["uint256", "(uint256,uint256,address)", "(uint256,uint256,address)"],
        [1, (31, 200, _RECIPIENT), (30, 200, _RECIPIENT)],
    )
    text = describe_dao_fee_mismatch(payload)
    assert text is not None
    assert "DaoFeePackageMismatch" in text
    assert "expected management=31" in text
    assert "on-chain management=30" in text
    assert _RECIPIENT in text
    assert describe_dao_fee_mismatch(bytes.fromhex("8697b10a")) is None

    class _Revert(Exception):
        def __init__(self, data: str):
            super().__init__("execution reverted")
            self.data = data

    message = clone_with_expected_fees_failure(_Revert("0x" + payload.hex()), sent=False)
    assert "DaoFeePackageMismatch" in message
    assert "Nothing was sent." in message
    assert "not recorded" not in message
    sent = clone_with_expected_fees_failure(_Revert("0x" + payload.hex()), sent=True)
    assert "would revert, not sent" in sent
    assert "Nothing was sent." not in sent
    assert "not recorded" not in sent


def test_failure_text_drops_provider_urls():
    class _Revert(Exception):
        def __init__(self, data: str):
            super().__init__("execution reverted https://lb.example/rpc/1/secret-key extra")
            self.data = data

    message = clone_with_expected_fees_failure(
        _Revert("0x" + ("11" * 32)),
        sent=False,
    )
    assert message is not None
    assert "secret-key" not in message
    assert "<rpc>" in message

def test_outcome_unknown_is_not_called_a_revert():
    from eth_typing import HexStr
    from ipor_fusion.errors import TransactionTimeout
    from ipor_fusion.types import TxHash
    from web3.types import Nonce

    tx_hash = "0x" + "ab" * 32
    exc = TransactionTimeout(
        f"timed out waiting for {tx_hash}",
        TxHash(HexStr(tx_hash)),
        Nonce(4),
    )
    message = clone_with_expected_fees_failure(exc, sent=True)
    assert message is not None
    assert tx_hash in message
    assert "look up" in message
    assert "before rerunning" in message
    assert "reverted" not in message
    assert "not recorded" not in message
    assert "Nothing was sent." not in message
    assert "DaoFeePackageMismatch" not in message


def test_raw_web3_timeout_is_outcome_unknown_not_a_revert():
    """The browser signer's browser_send waits for the receipt itself and lets web3's
    raw TimeExhausted bubble out unwrapped (no SDK TransactionTimeout). Its message
    carries the tx hash, which must not be read as revert data: a timed-out clone may
    still land, so it is outcome-unknown, never "would revert, not sent"."""
    from web3.exceptions import TimeExhausted

    tx_hash = "0x" + "ab" * 32
    exc = TimeExhausted(f"Transaction {tx_hash} is not in the chain after 600 seconds")
    message = clone_with_expected_fees_failure(exc, sent=True)
    assert message is not None
    assert "outcome is unknown" in message
    assert tx_hash in message
    assert "before rerunning" in message
    assert "would revert" not in message
    assert "reverted" not in message
    assert "not recorded" not in message
    assert "Nothing was sent." not in message
    assert "DaoFeePackageMismatch" not in message


def test_gas_estimate_revert_would_revert_and_was_not_sent():
    from web3.exceptions import ContractLogicError

    payload = DAO_FEE_PACKAGE_MISMATCH_SELECTOR + abi_encode(
        ["uint256", "(uint256,uint256,address)", "(uint256,uint256,address)"],
        [1, (31, 200, _RECIPIENT), (30, 200, _RECIPIENT)],
    )
    exc = ContractLogicError("execution reverted", data="0x" + payload.hex())
    message = clone_with_expected_fees_failure(exc, sent=True)
    assert message is not None
    assert "would revert, not sent" in message
    assert "DaoFeePackageMismatch" in message
    assert "expected management=31" in message
    assert "not recorded" not in message
    assert "Nothing was sent." not in message


def test_landed_transaction_error_names_the_hash():
    from eth_typing import HexStr
    from ipor_fusion.errors import TransactionError
    from ipor_fusion.types import TxHash

    payload = DAO_FEE_PACKAGE_MISMATCH_SELECTOR + abi_encode(
        ["uint256", "(uint256,uint256,address)", "(uint256,uint256,address)"],
        [1, (31, 200, _RECIPIENT), (30, 200, _RECIPIENT)],
    )
    tx_hash = "0x" + "cd" * 32
    exc = TransactionError(
        "execution reverted",
        TxHash(HexStr(tx_hash)),
        revert_reason="0x" + payload.hex(),
    )
    message = clone_with_expected_fees_failure(exc, sent=True)
    assert message is not None
    assert tx_hash in message
    assert "reverted on chain" in message
    assert "DaoFeePackageMismatch" in message
    assert "State was not updated." in message
    assert "not recorded" not in message
    assert "would revert, not sent" not in message
    assert "Nothing was sent." not in message


def test_send_without_revert_data_is_not_wrapped_as_a_revert():
    assert clone_with_expected_fees_failure(RuntimeError("node down"), sent=True) is None


class _Instance:
    """Stand-in for a FusionInstance: only the address fields matter here."""

    def __init__(self, **addrs):
        for name, value in addrs.items():
            setattr(self, name, value)


_PREVIEW_ADDRS = {
    "plasma_vault": "0x1111111111111111111111111111111111111111",
    "access_manager": "0x2222222222222222222222222222222222222222",
    "fee_manager": "0x3333333333333333333333333333333333333333",
    "rewards_manager": "0x4444444444444444444444444444444444444444",
    "withdraw_manager": "0x5555555555555555555555555555555555555555",
    "context_manager": "0x6666666666666666666666666666666666666666",
    "price_manager": "0x7777777777777777777777777777777777777777",
    "initial_owner": _OWNER,
}


def test_instance_addrs_reads_every_address_field():
    addrs = instance_addrs(_Instance(**_PREVIEW_ADDRS))
    assert addrs == _PREVIEW_ADDRS


def test_receipt_mismatch_is_empty_when_preview_equals_mined():
    assert receipt_mismatch(_PREVIEW_ADDRS, dict(_PREVIEW_ADDRS)) == []


def test_receipt_mismatch_names_each_differing_field():
    mined = dict(_PREVIEW_ADDRS)
    mined["plasma_vault"] = "0x9999999999999999999999999999999999999999"
    mined["fee_manager"] = "0x8888888888888888888888888888888888888888"
    mismatched = receipt_mismatch(_PREVIEW_ADDRS, mined)
    assert mismatched == ["plasma_vault", "fee_manager"]
    message = receipt_mismatch_message(mismatched, _PREVIEW_ADDRS, mined)
    assert "plasma_vault" in message
    assert _PREVIEW_ADDRS["plasma_vault"] in message
    assert mined["plasma_vault"] in message
    assert "do not re-clone" in message
