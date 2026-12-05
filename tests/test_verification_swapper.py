"""Encoder for UniversalTokenSwapperWithVerificationFuse.enter.

The selector and the golden calldata are pinned to the deployed mainnet
bytecode, not to a second call of the same encoder.

Bytecode check, 2026-12-05, ``0x9d147c2972195355Aa4D1c7ee6c169d46b3D31b4``:
``eth_getCode`` is 9972 bytes and contains ``PUSH4 0x44ce06fa``. It does not
contain the plain swapper enter selectors ``0x950ca9fa`` (LEGACY),
``0xc674d752`` (MIN_AMOUNT_OUT) or ``0x3b2607a8`` (TOKENS_TO_RETURN).
``MARKET_ID()`` = 1202, ``SLIPPAGE_REVERSE()`` = 0.98e18, ``EXECUTOR()`` =
``0x70D4912532Ef2fD2Aec18792D32720668cDE6960``. Sourcify full match the same
day: ``enter((address,address,uint256,(address[],bytes[],uint256[],address[])))``.
"""
from eth_abi import decode

import pytest

from deploy.encoders.verification_swapper import (
    BYTECODE_CHECKED,
    ENTER_SELECTOR,
    ENTER_SIGNATURE,
    FOREIGN_ENTER_SELECTORS,
    MAINNET_FUSE,
    MAINNET_SLIPPAGE_REVERSE_WAD,
    UniversalTokenSwapperWithVerificationFuse,
    encode_enter,
)

# Hand-built once from the signature above (eth_abi, 2026-12-05) and pasted.
# tokenIn 0x..01, tokenOut 0x..02, amountIn 3, one target 0x..04, calldata
# 0xabcd, ethAmount 5, one dust token 0x..06.
GOLDEN = bytes.fromhex(
    "44ce06fa"
    "0000000000000000000000000000000000000000000000000000000000000020"
    "0000000000000000000000000000000000000000000000000000000000000001"
    "0000000000000000000000000000000000000000000000000000000000000002"
    "0000000000000000000000000000000000000000000000000000000000000003"
    "0000000000000000000000000000000000000000000000000000000000000080"
    "0000000000000000000000000000000000000000000000000000000000000080"
    "00000000000000000000000000000000000000000000000000000000000000c0"
    "0000000000000000000000000000000000000000000000000000000000000140"
    "0000000000000000000000000000000000000000000000000000000000000180"
    "0000000000000000000000000000000000000000000000000000000000000001"
    "0000000000000000000000000000000000000000000000000000000000000004"
    "0000000000000000000000000000000000000000000000000000000000000001"
    "0000000000000000000000000000000000000000000000000000000000000020"
    "0000000000000000000000000000000000000000000000000000000000000002"
    "abcd000000000000000000000000000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000001"
    "0000000000000000000000000000000000000000000000000000000000000005"
    "0000000000000000000000000000000000000000000000000000000000000001"
    "0000000000000000000000000000000000000000000000000000000000000006"
)

TOKEN_IN = "0x0000000000000000000000000000000000000001"
TOKEN_OUT = "0x0000000000000000000000000000000000000002"
TARGET = "0x0000000000000000000000000000000000000004"
DUST = "0x0000000000000000000000000000000000000006"


def _golden_kwargs():
    return dict(
        token_in=TOKEN_IN,
        token_out=TOKEN_OUT,
        amount_in=3,
        targets=[TARGET],
        call_datas=[b"\xab\xcd"],
        eth_amounts=[5],
        tokens_dust_to_check=[DUST],
    )


def test_selector_is_the_bytecode_selector_not_a_plain_swapper_abi():
    assert BYTECODE_CHECKED == "2026-12-05"
    assert ENTER_SELECTOR == bytes.fromhex("44ce06fa")
    assert encode_enter(**_golden_kwargs())[:4] == ENTER_SELECTOR
    # The three ABIs ipor-fusion 4.4.0 would emit. A rehearsal that reused
    # UniversalTokenSwapperFuse.swap against this fuse sends one of these and
    # the delegatecall reverts — the bytecode does not dispatch them.
    assert set(FOREIGN_ENTER_SELECTORS) == {"LEGACY", "MIN_AMOUNT_OUT", "TOKENS_TO_RETURN"}
    assert ENTER_SELECTOR not in FOREIGN_ENTER_SELECTORS.values()
    assert ENTER_SIGNATURE.startswith("enter((address,address,uint256,(address[],bytes[],uint256[],address[]))")


def test_golden_calldata_matches_the_pinned_abi_encoding():
    out = encode_enter(**_golden_kwargs())
    assert out == GOLDEN
    token_in, token_out, amount_in, data = decode(
        ["(address,address,uint256,(address[],bytes[],uint256[],address[]))"],
        out[4:],
    )[0]
    targets, call_datas, eth_amounts, dust = data
    assert token_in == TOKEN_IN
    assert token_out == TOKEN_OUT
    assert amount_in == 3
    assert list(targets) == [TARGET]
    assert list(call_datas) == [b"\xab\xcd"]
    assert list(eth_amounts) == [5]
    assert list(dust) == [DUST]


def test_omitted_eth_amounts_are_zeros_and_dust_defaults_empty():
    out = encode_enter(
        token_in=TOKEN_IN,
        token_out=TOKEN_OUT,
        amount_in=1,
        targets=[TARGET, DUST],
        call_datas=[b"\x01", b"\x02"],
    )
    _, _, _, data = decode(
        ["(address,address,uint256,(address[],bytes[],uint256[],address[]))"],
        out[4:],
    )[0]
    assert list(data[2]) == [0, 0]
    assert list(data[3]) == []


def test_length_mismatch_and_bad_inputs_fail_loud():
    with pytest.raises(ValueError, match="same length"):
        encode_enter(
            token_in=TOKEN_IN, token_out=TOKEN_OUT, amount_in=1,
            targets=[TARGET], call_datas=[b"\x01", b"\x02"],
        )
    with pytest.raises(ValueError, match="eth_amounts"):
        encode_enter(
            token_in=TOKEN_IN, token_out=TOKEN_OUT, amount_in=1,
            targets=[TARGET], call_datas=[b"\x01"], eth_amounts=[1, 2],
        )
    with pytest.raises(TypeError, match="bytes"):
        encode_enter(
            token_in=TOKEN_IN, token_out=TOKEN_OUT, amount_in=1,
            targets=[TARGET], call_datas=["0xabcd"],
        )
    with pytest.raises(ValueError, match="amount_in"):
        encode_enter(
            token_in=TOKEN_IN, token_out=TOKEN_OUT, amount_in=-1,
            targets=[], call_datas=[],
        )
    with pytest.raises(ValueError, match="zero address"):
        encode_enter(
            token_in="0x0000000000000000000000000000000000000000",
            token_out=TOKEN_OUT, amount_in=1, targets=[], call_datas=[],
        )


def test_wrapper_returns_a_fuse_action_for_the_mainnet_instance():
    fuse = UniversalTokenSwapperWithVerificationFuse(MAINNET_FUSE)
    action = fuse.enter(**_golden_kwargs())
    assert action.fuse == MAINNET_FUSE
    assert action.data == GOLDEN
    assert MAINNET_SLIPPAGE_REVERSE_WAD == 980_000_000_000_000_000
