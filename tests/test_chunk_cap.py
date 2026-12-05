"""Per-chain transaction caps: gas (EIP-7825) and signed bytes (client txpool) for every packed transaction."""
import pytest
from eth_account import Account
from eth_utils import to_checksum_address

from deploy.batch import access_manager_txs, batch_caps, batch_gas_limit, chunk_plan
from deploy.tx_limits import CHAIN_TX_LIMITS, chain_tx_limits, signed_tx_size_bound

AM, VAULT, FACTORY = "0x" + "aa" * 20, "0x" + "bb" * 20, "0x" + "cc" * 20
MAINNET_GAS, MAINNET_BYTES = 16_777_216, 131_072


def _call(to, step, gas=100_000, size=4):
    return {"to": to, "data": "0x" + "ab" * size, "value": "0x0", "gas_used": gas, "step": step, "label": step}


def _steps(txs):
    return [c["step"] for t in txs for c in t["calls"]]


# --- the table ---------------------------------------------------------------------------------

def test_mainnet_row_is_eip7825_gas_and_geth_txpool_bytes():
    row = chain_tx_limits(1)
    assert (row.max_gas, row.max_signed_tx_bytes) == (MAINNET_GAS, MAINNET_BYTES)
    assert "EIP-7825" in row.source and "geth" in row.source


def test_nitro_chains_keep_the_smaller_byte_cap():
    assert chain_tx_limits(42161).max_signed_tx_bytes == 95_000


def test_every_row_is_bounded_by_eip7825():
    assert CHAIN_TX_LIMITS and all(0 < r.max_gas <= MAINNET_GAS and r.max_signed_tx_bytes > 0 for r in CHAIN_TX_LIMITS.values())


def test_chain_without_a_row_has_none():
    assert chain_tx_limits(999) is None and chain_tx_limits(31337) is None


# --- the signed-size bound ---------------------------------------------------------------------

@pytest.mark.parametrize("size", [0, 1, 55, 56, 255, 256, 65_535, 65_536, 130_000])
def test_size_bound_never_undercounts_a_signed_eip1559_tx(size):
    key = Account.create().key
    tx = {"type": 2, "chainId": 1, "nonce": 2**64 - 1, "maxPriorityFeePerGas": 2**128 - 1, "maxFeePerGas": 2**128 - 1,
          "gas": 2**64 - 1, "to": to_checksum_address("0x" + "11" * 20), "value": 0, "data": b"\xff" * size, "accessList": []}
    signed = len(Account.sign_transaction(tx, key).raw_transaction)
    assert signed <= signed_tx_size_bound(b"\xff" * size) <= signed + 40


def test_size_bound_grows_with_a_nonzero_value():
    assert signed_tx_size_bound(b"\x01", value=1) > signed_tx_size_bound(b"\x01")


# --- gas ceiling -------------------------------------------------------------------------------

def test_mainnet_gas_ceiling_is_eip7825_not_the_block_limit():
    assert batch_gas_limit(1, 45_000_000) == MAINNET_GAS
    assert batch_gas_limit(42161, 1_125_899_906_842_624) == MAINNET_GAS      # Arbitrum reports a ~1e15 block limit


def test_chain_without_a_row_keeps_the_block_limit_and_says_so():
    said = []
    caps = batch_caps(999, batch_gas_limit(999, 3_000_000), log=said.append)
    assert (caps.max_gas, caps.max_signed_tx_bytes, caps.row) == (30_000_000, None, False)
    assert caps.gas_budget == 24_000_000
    assert said and "999" in said[0] and "no per-chain" in said[0]


def test_mainnet_caps_budget_uses_the_configured_multiplier():
    caps = batch_caps(1, 45_000_000, gas_multiplier=1.25)
    assert caps.row and caps.gas_budget == 13_421_772 and caps.gas_multiplier == 1.25
    assert int(caps.gas_budget * caps.gas_multiplier) <= MAINNET_GAS


# --- the splitter ------------------------------------------------------------------------------

def test_gas_split_regression_9m_calls_no_longer_share_a_mainnet_transaction():
    """Before the cap, three 9M-gas vault calls packed as 18M + 9M: the first transaction broke EIP-7825."""
    calls = [_call(VAULT, s, gas=9_000_000) for s in "abc"]
    txs = access_manager_txs(calls, AM, {VAULT}, batch_gas_limit(1, 45_000_000), chain_id=1, gas_multiplier=1.25)
    assert [len(t["calls"]) for t in txs] == [1, 1, 1] and _steps(txs) == ["a", "b", "c"]
    assert all(t["gas_used"] <= MAINNET_GAS for t in txs)


def test_byte_split_regression_two_80kb_calls_no_longer_share_a_transaction():
    calls = [_call(VAULT, s, size=80_000) for s in "abc"]
    txs = access_manager_txs(calls, AM, {VAULT}, 30_000_000, chain_id=1, gas_multiplier=1.25)
    assert [len(t["calls"]) for t in txs] == [1, 1, 1] and _steps(txs) == ["a", "b", "c"]
    assert all(t["signed_bytes"] <= MAINNET_BYTES for t in txs)


def test_small_calls_still_share_one_transaction():
    calls = [_call(VAULT, f"s{i}") for i in range(50)]
    txs = access_manager_txs(calls, AM, {VAULT}, 30_000_000, chain_id=1, gas_multiplier=1.25)
    assert len(txs) == 1 and len(txs[0]["calls"]) == 50


def test_mixed_plan_keeps_order_and_every_chunk_is_within_both_caps():
    calls = [_call(FACTORY, "01_clone", gas=9_900_000, size=600)]
    for i in range(40):
        calls.append(_call(VAULT, f"v{i:02d}", gas=500_000 + 37_000 * (i % 7), size=3_000 + 1_900 * (i % 5)))
        if i % 13 == 12:
            calls.append(_call(FACTORY, f"feed{i}", gas=300_000, size=200))
    txs = access_manager_txs(calls, AM, {VAULT}, batch_gas_limit(1, 45_000_000), chain_id=1, gas_multiplier=1.25)
    assert _steps(txs) == [c["step"] for c in calls]
    assert len(txs) > 3
    for t in txs:
        assert t["gas_used"] <= 13_421_772 <= MAINNET_GAS and t["signed_bytes"] <= MAINNET_BYTES


def test_signed_bytes_is_measured_on_the_packed_transaction():
    txs = access_manager_txs([_call(VAULT, "a", size=1_000)], AM, {VAULT}, 30_000_000, chain_id=1, gas_multiplier=1.25)
    data = bytes.fromhex(txs[0]["data"][2:])
    assert txs[0]["signed_bytes"] == signed_tx_size_bound(data) and len(data) > 1_000      # execute() + multicall() framing


def test_standalone_calls_are_measured_too():
    txs = access_manager_txs([_call(FACTORY, "01_clone", size=600)], AM, {VAULT}, 30_000_000, chain_id=1, gas_multiplier=1.25)
    assert txs[0]["signed_bytes"] == signed_tx_size_bound(b"\xab" * 600)


# --- oversize single actions fail loudly -------------------------------------------------------

def test_one_call_over_the_byte_cap_is_refused_naming_the_cap():
    with pytest.raises(RuntimeError, match=r"131,072 signed bytes.*oversize"):
        access_manager_txs([_call(VAULT, "oversize", size=131_000)], AM, {VAULT}, 30_000_000, chain_id=1, gas_multiplier=1.25)


def test_standalone_call_over_the_byte_cap_is_refused():
    with pytest.raises(RuntimeError, match=r"131,072 signed bytes"):
        access_manager_txs([_call(FACTORY, "big_factory_call", size=131_000)], AM, {VAULT}, 30_000_000, chain_id=1, gas_multiplier=1.25)


def test_one_call_over_eip7825_gas_is_refused_naming_the_cap():
    with pytest.raises(RuntimeError, match=r"16,777,216.*oversize"):
        access_manager_txs([_call(VAULT, "oversize", gas=MAINNET_GAS + 1)], AM, {VAULT}, MAINNET_GAS, chain_id=1, gas_multiplier=1.25)


def test_one_call_the_configured_multiplier_would_push_past_eip7825_is_refused():
    with pytest.raises(RuntimeError, match=r"13,421,772"):
        access_manager_txs([_call(VAULT, "oversize", gas=14_000_000)], AM, {VAULT}, MAINNET_GAS, chain_id=1, gas_multiplier=1.25)


def test_multiplier_above_125_refuses_a_call_the_old_budget_would_sign_over_the_cap():
    """Regression: the fixed 80% budget (13,421,772) signed at 1.5 is 20,132,658 gas, which geth rejects under EIP-7825."""
    assert int(13_421_772 * 1.5) > MAINNET_GAS
    caps = batch_caps(1, 45_000_000, gas_multiplier=1.5)
    assert caps.gas_budget == 11_184_810
    assert int(caps.gas_budget * 1.5) <= MAINNET_GAS
    with pytest.raises(RuntimeError, match=r"gas_multiplier 1.5"):
        access_manager_txs([_call(VAULT, "oversize", gas=13_421_772)], AM, {VAULT}, MAINNET_GAS, chain_id=1, gas_multiplier=1.5)


def test_zero_multiplier_is_refused_but_an_omitted_key_uses_the_signer_default(tmp_path):
    """The schema leaves execution.gas_multiplier optional and the signer uses 1.25 when it is absent.
    A chain with no row keeps the gas-only split and does not need a multiplier at all."""
    import json
    from pathlib import Path
    from deploy.config import load_strategy
    from deploy.batch import gas_multiplier_from_execution

    raw = json.loads(Path("strategies/example-usdc-aave-base.json").read_text())
    del raw["execution"]["gas_multiplier"]
    path = tmp_path / "no-multiplier.json"
    path.write_text(json.dumps(raw))
    cfg = load_strategy(path)
    assert "gas_multiplier" not in cfg.raw["execution"]
    mult = gas_multiplier_from_execution(cfg.raw["execution"])
    assert mult == 1.25
    caps = batch_caps(1, 45_000_000, gas_multiplier=mult)
    assert caps.gas_budget == 13_421_772
    txs = access_manager_txs([_call(VAULT, s, gas=9_000_000) for s in "ab"], AM, {VAULT}, 45_000_000,
                             chain_id=1, gas_multiplier=mult)
    assert [len(t["calls"]) for t in txs] == [1, 1]
    said = []
    caps999 = batch_caps(999, 30_000_000, log=said.append)
    assert caps999.row is False and caps999.max_signed_tx_bytes is None and caps999.gas_budget == 24_000_000
    assert any("999" in line and "no per-chain" in line for line in said)
    txs999 = access_manager_txs([_call(VAULT, "big", size=140_000)], AM, {VAULT}, 30_000_000, chain_id=999)
    assert len(txs999) == 1 and txs999[0]["signed_bytes"] > MAINNET_BYTES
    with pytest.raises(RuntimeError, match="gas_multiplier"):
        batch_caps(1, MAINNET_GAS)
    with pytest.raises(RuntimeError, match="must be > 0"):
        gas_multiplier_from_execution({"gas_multiplier": 0})


def test_call_exactly_at_the_gas_budget_is_accepted():
    txs = access_manager_txs([_call(VAULT, "edge", gas=13_421_772)], AM, {VAULT}, MAINNET_GAS, chain_id=1, gas_multiplier=1.25)
    assert len(txs) == 1


def test_a_larger_legacy_limit_cannot_loosen_a_chain_row():
    txs = access_manager_txs([_call(VAULT, s, gas=9_000_000) for s in "ab"], AM, {VAULT}, 100_000_000, chain_id=1, gas_multiplier=1.25)
    assert len(txs) == 2


def test_chain_without_a_row_has_no_byte_cap():
    said = []
    txs = access_manager_txs([_call(VAULT, "big", size=140_000)], AM, {VAULT}, 30_000_000, chain_id=999, log=said.append)
    assert len(txs) == 1 and txs[0]["signed_bytes"] > MAINNET_BYTES
    assert said and "999" in said[0]


# --- the plan a reviewer reads -----------------------------------------------------------------

def test_chunk_plan_lists_caps_and_every_chunk():
    calls = [_call(VAULT, s, gas=9_000_000) for s in "ab"]
    txs = access_manager_txs(calls, AM, {VAULT}, MAINNET_GAS, chain_id=1, gas_multiplier=1.25)
    plan = chunk_plan(txs, batch_caps(1, MAINNET_GAS, gas_multiplier=1.25), chain_id=1)
    assert plan["chain_id"] == 1 and plan["max_gas"] == MAINNET_GAS and plan["max_signed_tx_bytes"] == MAINNET_BYTES
    assert plan["gas_multiplier"] == 1.25 and plan["chunks"][0]["label"].startswith("AccessManager.multicall")
    assert [c["calls"] for c in plan["chunks"]] == [["a"], ["b"]]
    assert all(c["gas_used"] <= plan["max_gas"] and c["signed_bytes"] <= plan["max_signed_tx_bytes"] for c in plan["chunks"])
