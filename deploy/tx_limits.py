"""Per-chain ceilings for ONE signed transaction: gas and signed bytes.

The batch planner (`deploy/batch.py`) packs many recorded calls into few transactions. Each packed
transaction must be accepted by the chain's ingress, so the planner needs both ceilings:

* gas: EIP-7825 caps the gas limit of any transaction at 16,777,216 (2^24)
  https://eips.ethereum.org/EIPS/eip-7825
* signed bytes: the node's mempool rejects a transaction whose RLP size is above its limit. go-ethereum
  `core/txpool/legacypool/legacypool.go`: `txMaxSize = 4 * txSlotSize` (128 KiB = 131,072 bytes), also
  used by op-geth and bor. Arbitrum's Nitro sequencer takes at most `MaxTxDataSize` = 95,000 bytes by default.

The rows mirror DAMM-Cap/DeFi-Kit `src/funds/upgrade/batch/limits.ts` (`CHAIN_TX_LIMITS`), checked
against the sources above on 2026-12-05. Only chains whose ceiling is published are listed. A chain with
no row (HyperEVM: its byte ceiling is unconfirmed and it uses its 30 M big block) keeps the old
block-gas split with no byte cap, and the planner says so.
"""
from __future__ import annotations

from dataclasses import dataclass

LIMITS_CHECKED = "2026-12-05"
EIP7825_TX_GAS_CAP = 16_777_216          # 2**24
GETH_TX_MAX_SIZE = 131_072               # 4 * 32 KiB
NITRO_MAX_TX_DATA_SIZE = 95_000


@dataclass(frozen=True, slots=True)
class ChainTxLimits:
    max_gas: int
    max_signed_tx_bytes: int
    source: str


_EIP7825 = "gas: EIP-7825 (2^24), https://eips.ethereum.org/EIPS/eip-7825"
_GETH = ("bytes: geth core/txpool/legacypool/legacypool.go txMaxSize = 4 * txSlotSize (128 KiB), "
         "https://github.com/ethereum/go-ethereum/blob/master/core/txpool/legacypool/legacypool.go")
_OP_GETH = ("bytes: op-geth core/txpool/legacypool/legacypool.go txMaxSize = 4 * txSlotSize (128 KiB), "
            "https://github.com/ethereum-optimism/op-geth/blob/optimism/core/txpool/legacypool/legacypool.go")
_BOR = ("bytes: bor core/txpool/legacypool/legacypool.go txMaxSize = 4 * txSlotSize (128 KiB), "
        "https://github.com/maticnetwork/bor/blob/master/core/txpool/legacypool/legacypool.go")
_NITRO = ("bytes: nitro execution/gethexec/sequencer.go MaxTxDataSize default 95000, "
          "https://github.com/OffchainLabs/nitro/blob/master/execution/gethexec/sequencer.go")

CHAIN_TX_LIMITS: dict[int, ChainTxLimits] = {
    1: ChainTxLimits(EIP7825_TX_GAS_CAP, GETH_TX_MAX_SIZE, f"{_EIP7825}; {_GETH}"),
    11155111: ChainTxLimits(EIP7825_TX_GAS_CAP, GETH_TX_MAX_SIZE, f"{_EIP7825}; {_GETH}"),
    10: ChainTxLimits(EIP7825_TX_GAS_CAP, GETH_TX_MAX_SIZE, f"{_EIP7825}; {_OP_GETH}"),
    8453: ChainTxLimits(EIP7825_TX_GAS_CAP, GETH_TX_MAX_SIZE, f"{_EIP7825}; {_OP_GETH}"),
    137: ChainTxLimits(EIP7825_TX_GAS_CAP, GETH_TX_MAX_SIZE, f"{_EIP7825}; {_BOR}"),
    # ArbOS 51 raised Arbitrum's per-transaction execution gas to 32 M; the tighter EIP-7825 value stays
    # the conservative bound, as in DeFi-Kit.
    42161: ChainTxLimits(EIP7825_TX_GAS_CAP, NITRO_MAX_TX_DATA_SIZE, f"{_EIP7825}; {_NITRO}"),
}


def chain_tx_limits(chain_id: int) -> ChainTxLimits | None:
    """The row for `chain_id`, or None when the chain has no published ceiling."""
    return CHAIN_TX_LIMITS.get(chain_id)


def _rlp_string_len(n: int) -> int:
    """RLP size of an n-byte string; one byte is charged 2 because it may be >= 0x80."""
    if n == 0:
        return 1
    if n == 1:
        return 2
    if n < 56:
        return 1 + n
    return 1 + (n.bit_length() + 7) // 8 + n


def _rlp_list_len(payload: int) -> int:
    return 1 + payload if payload < 56 else 1 + (payload.bit_length() + 7) // 8 + payload


def signed_tx_size_bound_len(data_len: int, value: int = 0) -> int:
    """Upper bound on go-ethereum's `tx.Size()` of a signed EIP-1559 transaction with `data_len` bytes of
    calldata. Fields are charged at their maximum width: chainId 4 B, nonce 8 B, both fees 16 B, gas 8 B,
    `to` 20 B, `r` and `s` 32 B; an empty access list and the one-byte yParity are exact; the type byte is
    included. A real transaction is up to ~40 B smaller, never larger."""
    value_rlp = 1 if value == 0 else _rlp_string_len(32)
    fixed = 5 + 9 + 17 + 17 + 9 + 21 + value_rlp + 1 + 1 + 33 + 33
    return 1 + _rlp_list_len(fixed + _rlp_string_len(data_len))


def signed_tx_size_bound(data: bytes, value: int = 0) -> int:
    return signed_tx_size_bound_len(len(data), value)
