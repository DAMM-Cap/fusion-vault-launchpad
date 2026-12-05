"""deploy.config._semantic_checks — cross-field rules the JSON schema can't express."""
import pytest

from deploy.config import _semantic_checks


def _base():
    return {
        "vault": {"underlying": "0xAAA"},
        "price_feeds": [{"asset": "0xAAA"}],
        "fees": {"recipients": []},
        "whitelist": {"enabled_at_launch": True, "initial_accounts": ["0x1"]},
        "transferability": {"enabled_at_launch": False},
    }


def test_valid_config_passes():
    _semantic_checks(_base())  # no raise


def test_fee_split_must_sum_to_10000():
    cfg = _base()
    cfg["fees"]["recipients"] = [{"split_bps": 6000}, {"split_bps": 3000}]
    with pytest.raises(ValueError, match="10000"):
        _semantic_checks(cfg)


def test_fee_split_exactly_10000_ok():
    cfg = _base()
    cfg["fees"]["recipients"] = [{"split_bps": 5000}, {"split_bps": 5000}]
    _semantic_checks(cfg)


def test_whitelist_disabled_with_accounts_raises():
    cfg = _base()
    cfg["whitelist"] = {"enabled_at_launch": False, "initial_accounts": ["0x1"]}
    with pytest.raises(ValueError, match="initial_accounts"):
        _semantic_checks(cfg)


def test_transferability_requires_irreversible_ack():
    cfg = _base()
    cfg["transferability"] = {"enabled_at_launch": True}
    with pytest.raises(ValueError, match="irreversible_ack"):
        _semantic_checks(cfg)


def test_transferability_with_ack_ok():
    cfg = _base()
    cfg["transferability"] = {"enabled_at_launch": True, "irreversible_ack": True}
    _semantic_checks(cfg)


def test_underlying_must_have_price_feed():
    cfg = _base()
    cfg["price_feeds"] = [{"asset": "0xBBB"}]  # underlying 0xAAA has no feed
    with pytest.raises(ValueError, match="price_feeds"):
        _semantic_checks(cfg)


# --- broadcast hygiene: public RPC warning (pure) ---
def test_public_rpc_hosts_are_flagged(capsys):
    from deploy.guards import warn_public_rpc
    warn_public_rpc("https://ethereum-rpc.publicnode.com")
    assert "PUBLIC endpoint" in capsys.readouterr().out
    warn_public_rpc("https://eth-mainnet.g.alchemy.com/v2/key")
    assert capsys.readouterr().out == ""


# --- flash-loan callback wiring (deploy.callbacks, enforced at load) ---
def test_flash_loan_fuse_requires_callback_handler_entry():
    cfg = _base()
    cfg["fuses"] = [{"name": "MorphoFlashLoanFuse"}]
    with pytest.raises(ValueError, match="callback handlers"):
        _semantic_checks(cfg)


def test_flash_loan_fuse_with_callback_handler_ok():
    cfg = _base()
    cfg["fuses"] = [{"name": "MorphoFlashLoanFuse"}]
    cfg["callback_handlers"] = [
        {"handler": "CallbackHandlerMorpho", "sender": "morpho_blue", "signature": "onMorphoFlashLoan(uint256,bytes)"}
    ]
    _semantic_checks(cfg)


def test_expected_dao_fee_package_rejects_zero_recipient():
    cfg = _base()
    cfg["vault"]["expected_dao_fee_package"] = {
        "management_fee": 30,
        "performance_fee": 200,
        "fee_recipient": "0x" + "00" * 20,
    }
    with pytest.raises(ValueError, match="zero address"):
        _semantic_checks(cfg)


def test_mode_a_without_owner_grant_is_refused_at_load():
    cfg = _base()
    cfg["vault"]["deployer_temporary_owner"] = True
    cfg["vault"]["initial_owner_override"] = "0x1111111111111111111111111111111111111111"
    cfg["roles"] = {"execution_delay_seconds": 0, "grants": []}
    with pytest.raises(ValueError, match="OWNER_ROLE"):
        _semantic_checks(cfg)


def test_mode_a_with_owner_grant_and_floor_passes_load():
    cfg = _base()
    owner = "0x1111111111111111111111111111111111111111"
    cfg["vault"]["deployer_temporary_owner"] = True
    cfg["vault"]["initial_owner_override"] = owner
    cfg["roles"] = {
        "execution_delay_seconds": 0,
        "minimal_execution_delays": [{"role": "OWNER_ROLE", "delay_seconds": 86400}],
        "grants": [{"role": "OWNER_ROLE", "account": owner, "execution_delay_seconds": 86400}],
    }
    _semantic_checks(cfg)


def test_mode_a_nonzero_guardian_floor_is_refused_at_load():
    cfg = _base()
    owner = "0x1111111111111111111111111111111111111111"
    cfg["vault"]["deployer_temporary_owner"] = True
    cfg["vault"]["initial_owner_override"] = owner
    cfg["roles"] = {
        "execution_delay_seconds": 0,
        "minimal_execution_delays": [{"role": "GUARDIAN_ROLE", "delay_seconds": 60}],
        "grants": [
            {"role": "OWNER_ROLE", "account": owner, "execution_delay_seconds": 0},
            {"role": "GUARDIAN_ROLE", "account": owner, "execution_delay_seconds": 60},
        ],
    }
    with pytest.raises(ValueError, match="floor for GUARDIAN_ROLE"):
        _semantic_checks(cfg)
