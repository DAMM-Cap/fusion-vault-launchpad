"""Encode ``UniversalTokenSwapperWithVerificationFuse.enter``.

``ipor-fusion`` 4.4.0 encodes the plain ``UniversalTokenSwapperFuse`` revisions
(``UniversalTokenSwapperFuse.swap``) and does not mention this fuse. Its
``enter`` is a different tuple: no ``minAmountOut``, and the inner data carries
``ethAmounts`` and ``tokensDustToCheck``.

ABI pinned to the deployed mainnet instance
``0x9d147c2972195355Aa4D1c7ee6c169d46b3D31b4`` (Sourcify full match, bytecode
read 2026-12-05):

- ``PUSH4 0x44ce06fa`` is in the runtime bytecode (9972 bytes); the plain
  swapper selectors ``0x950ca9fa``, ``0xc674d752`` and ``0x3b2607a8`` are not.
- ``MARKET_ID()`` = 1202, ``SLIPPAGE_REVERSE()`` = 0.98e18 (a fixed 2% USD
  cap; there is no slippage substrate and no ``minAmountOut`` field),
  ``EXECUTOR()`` = ``0x70D4912532Ef2fD2Aec18792D32720668cDE6960``.
- Sourcify ABI: ``enter((address,address,uint256,(address[],bytes[],uint256[],address[])))``.

The route must deliver ``tokenOut`` to that executor, not to the vault. A
route that pays the vault directly, or whose USD out/in is below
``SLIPPAGE_REVERSE``, reverts ``UniversalTokenSwapperFuseSlippageFail()``
(``0xda648573``). Substrate words for this family are
``universal_selector_substrate`` (see ``deploy/encoders/substrates.py``).
"""
from __future__ import annotations

from eth_abi import encode
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

# Sourcify full match + eth_getCode, mainnet, 2026-12-05.
MAINNET_FUSE = "0x9d147c2972195355Aa4D1c7ee6c169d46b3D31b4"
MAINNET_MARKET_ID = 1202
MAINNET_EXECUTOR = "0x70D4912532Ef2fD2Aec18792D32720668cDE6960"
MAINNET_SLIPPAGE_REVERSE_WAD = 98 * 10**16  # 0.98e18, fixed 2% cap
BYTECODE_CHECKED = "2026-12-05"

ENTER_SIGNATURE = "enter((address,address,uint256,(address[],bytes[],uint256[],address[])))"
ENTER_SELECTOR = bytes.fromhex("44ce06fa")
_ENTER_TUPLE = "(address,address,uint256,(address[],bytes[],uint256[],address[]))"

# Selectors of the plain UniversalTokenSwapperFuse revisions in ipor-fusion
# 4.4.0. None of them is in the mainnet WithVerification bytecode (2026-12-05);
# sending one to that fuse reverts.
FOREIGN_ENTER_SELECTORS = {
    "LEGACY": bytes.fromhex("950ca9fa"),
    "MIN_AMOUNT_OUT": bytes.fromhex("c674d752"),
    "TOKENS_TO_RETURN": bytes.fromhex("3b2607a8"),
}

_hashed = function_signature_to_4byte_selector(ENTER_SIGNATURE)
if _hashed != ENTER_SELECTOR:
    raise RuntimeError(
        f"{ENTER_SIGNATURE} hashes to 0x{_hashed.hex()}, not the bytecode selector "
        f"0x{ENTER_SELECTOR.hex()} ({MAINNET_FUSE}, checked {BYTECODE_CHECKED})"
    )


def _address(value: str, label: str) -> str:
    try:
        addr = Web3.to_checksum_address(value)
    except Exception as exc:
        raise ValueError(f"{label} is not an address: {value!r}") from exc
    if int(addr, 16) == 0:
        raise ValueError(f"{label} is the zero address")
    return addr


def _amount(value: int, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative int, got {value!r}")
    return value


def encode_enter(
    *,
    token_in: str,
    token_out: str,
    amount_in: int,
    targets: list[str],
    call_datas: list[bytes],
    eth_amounts: list[int] | None = None,
    tokens_dust_to_check: list[str] | None = None,
) -> bytes:
    """Calldata for ``enter``, selector included.

    ``eth_amounts`` defaults to a zero per target (an ERC-20 route forwards no
    ETH). ``tokens_dust_to_check`` defaults to empty; every address in it must
    be a granted token substrate or the fuse reverts. ``targets``,
    ``call_datas`` and ``eth_amounts`` must be the same length — the executor
    reverts ``SwapExecutorEthInvalidArrayLength`` otherwise.
    """
    token_in = _address(token_in, "token_in")
    token_out = _address(token_out, "token_out")
    amount_in = _amount(amount_in, "amount_in")
    if len(targets) != len(call_datas):
        raise ValueError(
            f"targets and call_datas must have the same length, got {len(targets)} and {len(call_datas)}"
        )
    if eth_amounts is None:
        eth_amounts = [0] * len(targets)
    elif len(eth_amounts) != len(targets):
        raise ValueError(
            f"eth_amounts and targets must have the same length, got {len(eth_amounts)} and {len(targets)}"
        )
    if tokens_dust_to_check is None:
        tokens_dust_to_check = []

    encoded_targets = [_address(t, f"targets[{i}]") for i, t in enumerate(targets)]
    encoded_dust = [_address(t, f"tokens_dust_to_check[{i}]") for i, t in enumerate(tokens_dust_to_check)]
    encoded_calls: list[bytes] = []
    for i, call_data in enumerate(call_datas):
        if not isinstance(call_data, (bytes, bytearray)):
            raise TypeError(f"call_datas[{i}] must be bytes, got {type(call_data).__name__}")
        encoded_calls.append(bytes(call_data))
    encoded_eth = [_amount(n, f"eth_amounts[{i}]") for i, n in enumerate(eth_amounts)]

    body = encode(
        [_ENTER_TUPLE],
        [(token_in, token_out, amount_in, (encoded_targets, encoded_calls, encoded_eth, encoded_dust))],
    )
    return ENTER_SELECTOR + body


class UniversalTokenSwapperWithVerificationFuse:
    """Rehearsal wrapper. Returns an SDK ``FuseAction`` for ``PlasmaVault.execute``.

    Pass the fuse address the vault actually carries. On mainnet market 1202
    that is ``MAINNET_FUSE`` (ipor-abi key
    ``SwapFuseUniversalTokenSwapperWithVerificationV2``).
    """

    def __init__(self, address: str):
        self.address = _address(address, "fuse")

    def enter(
        self,
        *,
        token_in: str,
        token_out: str,
        amount_in: int,
        targets: list[str],
        call_datas: list[bytes],
        eth_amounts: list[int] | None = None,
        tokens_dust_to_check: list[str] | None = None,
    ):
        from ipor_fusion.core.fuse_action import FuseAction

        return FuseAction(
            fuse=self.address,
            data=encode_enter(
                token_in=token_in,
                token_out=token_out,
                amount_in=amount_in,
                targets=targets,
                call_datas=call_datas,
                eth_amounts=eth_amounts,
                tokens_dust_to_check=tokens_dust_to_check,
            ),
        )
