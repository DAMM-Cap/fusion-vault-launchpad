"""Pin the DAO fee package at clone time.

`ipor-fusion` 4.4.0 wraps `FusionFactory.clone` only. FusionFactory v11 adds
`cloneWithExpectedFees`, which reverts with `DaoFeePackageMismatch` unless the
package at the chosen index equals the one the caller read. Verified 2026-12-05
against `IPOR-Labs/ipor-fusion@4c88021`
(`contracts/factory/FusionFactory.sol`, `FusionFactoryStorageLib.FeePackage`,
`FusionFactoryLogicLib.DaoFeePackageMismatch`) and against Ethereum mainnet
FusionFactory `0xcd05909C4A1F8E501e4ED554cEF4Ed5E48D9b852` (version 11,
implementation `0x26Fe8626eC49FEFEd671d9B99673Fe888F86e5D6`). Selector
`0xbd90823e` is in that implementation's bytecode and absent from the v10
implementation `0xCDc4429CC74B0878c7Cb47685c01D21c8bAc0A1F` at block
26,539,598. The proxy itself is 163 bytes and does not contain the selector;
the check has to read the EIP-1967 implementation.

Fee units are the factory's: 10000 = 100%. On that read, global package 1 was
management 30 (0.30%), performance 200 (2%), recipient
`0xF6a9bd8F6DC537675D499Ac1CA14f2c55d8b5569`. A sender with no business-client
packages falls back to the global list; a sender with its own list is checked
against that list instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

# Solidity: cloneWithExpectedFees(string,string,address,uint256,address,uint256,(uint256,uint256,address))
CLONE_WITH_EXPECTED_FEES_SIG = (
    "cloneWithExpectedFees(string,string,address,uint256,address,uint256,(uint256,uint256,address))"
)
CLONE_WITH_EXPECTED_FEES_SELECTOR = function_signature_to_4byte_selector(CLONE_WITH_EXPECTED_FEES_SIG)
CLONE_WITH_EXPECTED_FEES_TYPES = [
    "string",
    "string",
    "address",
    "uint256",
    "address",
    "uint256",
    "(uint256,uint256,address)",
]

# Solidity: error DaoFeePackageMismatch(uint256,(uint256,uint256,address),(uint256,uint256,address))
DAO_FEE_PACKAGE_MISMATCH_SIG = (
    "DaoFeePackageMismatch(uint256,(uint256,uint256,address),(uint256,uint256,address))"
)
DAO_FEE_PACKAGE_MISMATCH_SELECTOR = function_signature_to_4byte_selector(DAO_FEE_PACKAGE_MISMATCH_SIG)
_MISMATCH_TYPES = ["uint256", "(uint256,uint256,address)", "(uint256,uint256,address)"]

# keccak256("eip1967.proxy.implementation") - 1. FusionFactory is UUPS.
EIP1967_IMPLEMENTATION_SLOT = bytes.fromhex(
    "360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
)

PACKAGE_KEY = "expected_dao_fee_package"
_PACKAGE_FIELDS = ("management_fee", "performance_fee", "fee_recipient")
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}$")
_URL = re.compile(r"https?://\S+")


@dataclass(frozen=True, slots=True)
class ExpectedDaoFeePackage:
    """The package `cloneWithExpectedFees` must find at `dao_fee_package_index`."""

    management_fee: int
    performance_fee: int
    fee_recipient: str

    def as_tuple(self) -> tuple[int, int, str]:
        return (self.management_fee, self.performance_fee, self.fee_recipient)


@dataclass(frozen=True, slots=True)
class SelectorCheck:
    exposed: bool
    implementation: str | None


def parse_expected_dao_fee_package(vault: Mapping[str, Any]) -> ExpectedDaoFeePackage | None:
    """The strategy's fee pin, or None when plain `clone` should be used.

    A missing key and an explicit null both mean plain `clone`. A present
    object that is not a complete package raises: a typo must not silently
    drop the pin.
    """
    if PACKAGE_KEY not in vault or vault[PACKAGE_KEY] is None:
        return None
    raw = vault[PACKAGE_KEY]
    if not isinstance(raw, Mapping):
        raise ValueError(
            "vault.expected_dao_fee_package must be an object with management_fee, "
            f"performance_fee and fee_recipient, got {type(raw).__name__}"
        )
    missing = [field for field in _PACKAGE_FIELDS if field not in raw]
    if missing:
        raise ValueError(
            "vault.expected_dao_fee_package missing " + ", ".join(missing)
        )
    unknown = sorted(set(raw) - set(_PACKAGE_FIELDS))
    if unknown:
        raise ValueError(
            "vault.expected_dao_fee_package has unknown fields " + ", ".join(unknown)
        )
    return ExpectedDaoFeePackage(
        management_fee=_fee_units(raw["management_fee"], "management_fee"),
        performance_fee=_fee_units(raw["performance_fee"], "performance_fee"),
        fee_recipient=_recipient(raw["fee_recipient"]),
    )


def encode_clone_with_expected_fees(
    *,
    asset_name: str,
    asset_symbol: str,
    underlying_token: str,
    redemption_delay_seconds: int,
    owner: str,
    dao_fee_package_index: int,
    expected: ExpectedDaoFeePackage,
) -> bytes:
    """Selector + ABI args for `cloneWithExpectedFees`. Addresses are EIP-55."""
    delay = _non_negative_int(redemption_delay_seconds, "redemption_delay_seconds")
    index = _non_negative_int(dao_fee_package_index, "dao_fee_package_index")
    body = abi_encode(
        CLONE_WITH_EXPECTED_FEES_TYPES,
        [
            asset_name,
            asset_symbol,
            Web3.to_checksum_address(underlying_token),
            delay,
            Web3.to_checksum_address(owner),
            index,
            expected.as_tuple(),
        ],
    )
    return CLONE_WITH_EXPECTED_FEES_SELECTOR + body


def decode_clone_with_expected_fees(calldata: bytes) -> dict[str, Any]:
    """Inverse of `encode_clone_with_expected_fees`. Raises if the selector differs."""
    if len(calldata) < 4 or calldata[:4] != CLONE_WITH_EXPECTED_FEES_SELECTOR:
        actual = calldata[:4].hex() if len(calldata) >= 4 else "<too short>"
        raise ValueError(
            f"calldata selector 0x{actual} is not cloneWithExpectedFees "
            f"(0x{CLONE_WITH_EXPECTED_FEES_SELECTOR.hex()})"
        )
    (
        asset_name,
        asset_symbol,
        underlying_token,
        redemption_delay_seconds,
        owner,
        dao_fee_package_index,
        package,
    ) = abi_decode(CLONE_WITH_EXPECTED_FEES_TYPES, calldata[4:])
    management_fee, performance_fee, fee_recipient = package
    return {
        "asset_name": asset_name,
        "asset_symbol": asset_symbol,
        "underlying_token": Web3.to_checksum_address(underlying_token),
        "redemption_delay_seconds": redemption_delay_seconds,
        "owner": Web3.to_checksum_address(owner),
        "dao_fee_package_index": dao_fee_package_index,
        "management_fee": management_fee,
        "performance_fee": performance_fee,
        "fee_recipient": Web3.to_checksum_address(fee_recipient),
    }


def implementation_from_slot(raw: bytes) -> str | None:
    """EIP-1967 implementation address, or None when the slot is empty or not an address."""
    data = bytes(raw)
    if len(data) != 32 or data[:12] != b"\x00" * 12:
        return None
    address = data[12:]
    if address == b"\x00" * 20:
        return None
    return Web3.to_checksum_address(address)


def selector_check(
    proxy_code: bytes,
    implementation_slot: bytes,
    implementation_code: bytes | None,
) -> SelectorCheck:
    """Whether this factory can accept `cloneWithExpectedFees`.

    The selector is matched against bytecode the way the v10/v11 comparison was
    done: present in the proxy code, or present in the EIP-1967 implementation.
    A UUPS proxy's own code does not contain it.
    """
    implementation = implementation_from_slot(implementation_slot)
    in_proxy = CLONE_WITH_EXPECTED_FEES_SELECTOR in bytes(proxy_code)
    in_impl = (
        implementation is not None
        and implementation_code is not None
        and CLONE_WITH_EXPECTED_FEES_SELECTOR in bytes(implementation_code)
    )
    return SelectorCheck(exposed=in_proxy or in_impl, implementation=implementation)


def missing_selector_message(factory: str, *, implementation: str | None) -> str:
    selector = f"0x{CLONE_WITH_EXPECTED_FEES_SELECTOR.hex()}"
    if implementation:
        where = f"its implementation {implementation} does not contain selector {selector}"
    else:
        where = (
            "no EIP-1967 implementation could be read and the address's bytecode "
            f"does not contain selector {selector}"
        )
    return (
        f"refusing to clone: vault.expected_dao_fee_package is set, but FusionFactory {factory} "
        f"does not expose cloneWithExpectedFees ({where}). That entry point arrived with "
        "FusionFactory v11. Omit expected_dao_fee_package to use plain clone, or point the "
        "context at a factory that has the function."
    )


def describe_dao_fee_mismatch(data: bytes) -> str | None:
    """A loud explanation of `DaoFeePackageMismatch`, or None if `data` is not that error."""
    payload = bytes(data)
    if len(payload) < 4 or payload[:4] != DAO_FEE_PACKAGE_MISMATCH_SELECTOR:
        return None
    try:
        index, expected, actual = abi_decode(_MISMATCH_TYPES, payload[4:])
    except DecodingError:
        return (
            "FusionFactory.cloneWithExpectedFees reverted with DaoFeePackageMismatch "
            f"(selector 0x{DAO_FEE_PACKAGE_MISMATCH_SELECTOR.hex()}) "
            "but the payload could not be decoded."
        )
    expected_fee, expected_performance, expected_recipient = expected
    actual_fee, actual_performance, actual_recipient = actual
    return (
        "FusionFactory.cloneWithExpectedFees reverted with DaoFeePackageMismatch: "
        f"index {index} expected management={expected_fee} performance={expected_performance} "
        f"recipient={Web3.to_checksum_address(expected_recipient)}; "
        f"on-chain management={actual_fee} performance={actual_performance} "
        f"recipient={Web3.to_checksum_address(actual_recipient)} "
        "(factory units, 10000 = 100%). The package changed after it was read, "
        "or vault.expected_dao_fee_package does not match the package this sender's clone would pin "
        "(a business client's own packages are checked before the global ones)."
    )


# A sent transaction whose outcome is unknown. `TransactionTimeout` and
# `TransactionOutcomeUnknown` are the SDK's wrappers; `TimeExhausted` is web3's raw
# receipt-wait timeout, which the browser signer's `browser_send` lets bubble out
# unwrapped (deploy/browser_signer.py) and which `TransactionTimeout` itself inherits.
# Classifying by type keeps a tx hash inside such an exception's message from being
# read as revert data and a timed-out clone from being mislabelled "would revert".
_OUTCOME_UNKNOWN_NAMES = frozenset(
    {"TransactionOutcomeUnknown", "TransactionTimeout", "TimeExhausted"}
)
_INSTANCE_ADDRESS_FIELDS = (
    "plasma_vault",
    "access_manager",
    "fee_manager",
    "rewards_manager",
    "withdraw_manager",
    "context_manager",
    "price_manager",
    "initial_owner",
)


def _exc_class_names(exc: BaseException) -> frozenset[str]:
    return frozenset(cls.__name__ for cls in type(exc).__mro__)


def is_outcome_unknown(exc: BaseException) -> bool:
    """A sent transaction whose fate is unknown (the post or the receipt wait
    failed): it may still land, so it must never be called a revert or a no-send."""
    return not _OUTCOME_UNKNOWN_NAMES.isdisjoint(_exc_class_names(exc))


def is_landed_revert(exc: BaseException) -> bool:
    """A transaction that landed and reverted (the SDK's `TransactionError`),
    kept apart from an outcome-unknown post that merely shares a base."""
    names = _exc_class_names(exc)
    return "TransactionError" in names and _OUTCOME_UNKNOWN_NAMES.isdisjoint(names)


def _tx_hash_of(exc: BaseException) -> str | None:
    tx_hash = getattr(exc, "tx_hash", None)
    return str(tx_hash) if tx_hash else None


def outcome_unknown_message(exc: BaseException) -> str:
    """A sent clone whose receipt never confirmed: never call it reverted. The raw
    exception (tx hash included, provider URLs redacted) is shown for the lookup."""
    tx_hash = _tx_hash_of(exc)
    where = f"tx_hash {tx_hash} (or the signer's nonce)" if tx_hash else "the signer's nonce"
    return (
        "FusionFactory.cloneWithExpectedFees was sent but its outcome is unknown "
        f"({redact_urls(str(exc))}). The transaction may still land; look up {where} "
        "before rerunning, so a resend cannot double-clone."
    )


def landed_revert_message(exc: BaseException) -> str:
    """A clone that landed on chain and reverted. The vault was not created."""
    tx_hash = _tx_hash_of(exc)
    payload = revert_payload(exc)
    detail = describe_dao_fee_mismatch(payload) if payload is not None else None
    if detail is None:
        reason = getattr(exc, "revert_reason", None)
        shown = redact_urls(str(reason)) if reason else redact_urls(str(exc))
        detail = f"FusionFactory.cloneWithExpectedFees reverted with {shown}."
    where = f" (tx {tx_hash})" if tx_hash else ""
    return f"{detail} The transaction reverted on chain{where}. State was not updated."


def would_revert_message(exc: BaseException, *, sent: bool) -> str | None:
    """A preview or a pre-send estimate that reverted; None if it carried no data."""
    payload = revert_payload(exc)
    if payload is None:
        return None
    detail = describe_dao_fee_mismatch(payload)
    if detail is None:
        detail = f"FusionFactory.cloneWithExpectedFees reverted ({redact_urls(str(exc))})."
    tail = "It would revert, not sent." if sent else "Nothing was sent."
    return f"{detail} {tail}"


def clone_with_expected_fees_failure(exc: BaseException, *, sent: bool) -> str | None:
    """Operator-facing text for a clone that failed, or None when the exception
    carried no revert data and the caller should re-raise it unchanged.

    Classified by type before any payload is read, so a timeout whose message
    happens to contain a 32-byte hash is never mistaken for a fee mismatch:
    an outcome-unknown post may still land (never "reverted"), a `TransactionError`
    landed and reverted, and anything else with revert data would revert unsent."""
    if is_outcome_unknown(exc):
        return outcome_unknown_message(exc)
    if is_landed_revert(exc):
        return landed_revert_message(exc)
    return would_revert_message(exc, sent=sent)


def instance_addrs(instance: object) -> dict[str, str]:
    """The eight addresses of a `FusionInstance` as checksummed strings."""
    return {name: str(getattr(instance, name)) for name in _INSTANCE_ADDRESS_FIELDS}


def receipt_mismatch(preview: Mapping[str, str], mined: Mapping[str, str]) -> list[str]:
    """The address fields whose mined value differs from the previewed one."""
    return [
        name
        for name in _INSTANCE_ADDRESS_FIELDS
        if str(preview.get(name)) != str(mined.get(name))
    ]


def receipt_mismatch_message(
    mismatched: list[str],
    preview: Mapping[str, str],
    mined: Mapping[str, str],
) -> str:
    """Loud text for a mined clone whose addresses differ from the preview."""
    lines = "; ".join(
        f"{name}: preview {preview.get(name)} -> mined {mined.get(name)}"
        for name in mismatched
    )
    return (
        "the mined clone receipt holds different addresses than the preview "
        f"({lines}). The mined addresses were recorded and the vault exists; look up "
        "the transaction and reconcile before rerunning — do not re-clone."
    )


def revert_payload(exc: BaseException) -> bytes | None:
    """Raw revert bytes from a web3 or SDK exception, if it carried any."""
    for value in (
        getattr(exc, "data", None),
        getattr(exc, "message", None),
        getattr(exc, "revert_reason", None),
        str(exc),
    ):
        parsed = _as_revert_bytes(value)
        if parsed is not None:
            return parsed
    return None


def redact_urls(text: str) -> str:
    """Drop provider URLs before an error is printed. A pasted log must not carry a key."""
    return _URL.sub("<rpc>", text)


def eip1967_slot_int() -> int:
    return int.from_bytes(EIP1967_IMPLEMENTATION_SLOT, "big")


def _fee_units(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(
            f"vault.expected_dao_fee_package.{field} must be a non-negative integer "
            f"(factory units, 10000 = 100%), got {value!r}"
        )
    return value


def _non_negative_int(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a non-negative integer, got {value!r}")
    return value


def _recipient(value: object) -> str:
    if not isinstance(value, str) or _ADDRESS.fullmatch(value) is None:
        raise ValueError(
            "vault.expected_dao_fee_package.fee_recipient must be a 20-byte hex address, "
            f"got {value!r}"
        )
    address = Web3.to_checksum_address(value)
    if int(address, 16) == 0:
        raise ValueError(
            "vault.expected_dao_fee_package.fee_recipient must not be the zero address"
        )
    return address


def _as_revert_bytes(value: object) -> bytes | None:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value) if len(value) >= 4 else None
    if isinstance(value, dict):
        for key in ("data", "result"):
            if key in value:
                parsed = _as_revert_bytes(value[key])
                if parsed is not None:
                    return parsed
        return None
    if not isinstance(value, str):
        return None
    match = re.search(r"0x([0-9a-fA-F]{8,})", value)
    if match is None:
        return None
    hexpart = match.group(1)
    if len(hexpart) % 2:
        hexpart = hexpart[:-1]
    try:
        raw = bytes.fromhex(hexpart)
    except ValueError:
        return None
    return raw if len(raw) >= 4 else None
