"""Calldata and refusal rules for the Mode A handoff. No chain, no SDK required
except the one test that locks the encoding to ipor-fusion 4.x."""
from eth_abi import decode as abi_decode

import pytest

from deploy.handoff import (
    GRANT_ROLE_SELECTOR,
    HandoffRefused,
    MULTICALL_SELECTOR,
    OWNER_ROLE_NAME,
    RENOUNCE_ROLE_SELECTOR,
    SET_FLOORS_SELECTOR,
    UINT32_MAX,
    assign_alpha_problems,
    build_handoff,
    encode_grant,
    encode_set_floors,
    grant_delay,
    handoff_problems,
    refuse_known_signer,
    predicted_held_roles,
    renounce_order,
)

OWNER = "0x1111111111111111111111111111111111111111"
DEPLOYER = "0x2222222222222222222222222222222222222222"
ATOMIST = "0x3333333333333333333333333333333333333333"
VAULT = "0x4444444444444444444444444444444444444444"

ROLE_IDS = {
    "OWNER_ROLE": 1,
    "GUARDIAN_ROLE": 2,
    "ATOMIST_ROLE": 100,
    "ALPHA_ROLE": 200,
    "FUSE_MANAGER_ROLE": 300,
    "WHITELIST_ROLE": 800,
}


def _raw(*, floors=None, grants=None, default_delay=0, override=OWNER):
    return {
        "vault": {
            "deployer_temporary_owner": True,
            "initial_owner_override": override,
        },
        "roles": {
            "execution_delay_seconds": default_delay,
            "minimal_execution_delays": floors if floors is not None else [
                {"role": "ATOMIST_ROLE", "delay_seconds": 3 * 86400},
                {"role": "OWNER_ROLE", "delay_seconds": 14 * 86400},
            ],
            "grants": grants if grants is not None else [
                {"role": "OWNER_ROLE", "account": OWNER, "execution_delay_seconds": 14 * 86400},
                {"role": "ATOMIST_ROLE", "account": ATOMIST, "execution_delay_seconds": 3 * 86400},
                {"role": "GUARDIAN_ROLE", "account": OWNER, "execution_delay_seconds": 0},
                {"role": "WHITELIST_ROLE", "account": OWNER},
            ],
        },
        "price_feeds": [],
        "instant_withdrawal": {"order": []},
        "pre_hooks": [],
    }


def _plan(raw=None, held=None):
    raw = raw if raw is not None else _raw()
    if held is None:
        held = [("ATOMIST_ROLE", 100), ("OWNER_ROLE", 1), ("FUSE_MANAGER_ROLE", 300)]
    return build_handoff(raw, deployer=DEPLOYER, vault=VAULT, held_roles=held, role_ids=ROLE_IDS)


def test_zero_grant_delay_is_not_replaced_by_the_default():
    """``11_roles`` uses ``or``, so a configured 0 falls through. The handoff must not."""
    assert grant_delay({"execution_delay_seconds": 0}, 7) == 0
    assert grant_delay({}, 7) == 7
    raw = _raw(default_delay=7)
    raw["roles"]["grants"][2]["execution_delay_seconds"] = 0
    plan = _plan(raw)
    guardian = next(c for c in plan.inner if c.key.startswith("GUARDIAN_ROLE"))
    assert guardian.args["execution_delay_seconds"] == 0


def test_multicall_order_is_floors_then_grants_then_renounce_owner_last():
    plan = _plan()
    kinds = [c.kind for c in plan.inner]
    assert kinds[0] == "floors"
    assert "grant" in kinds
    assert kinds[-1] == "renounce"
    assert plan.inner[-1].key == OWNER_ROLE_NAME
    renounces = [c.key for c in plan.inner if c.kind == "renounce"]
    assert renounces == ["ATOMIST_ROLE", "FUSE_MANAGER_ROLE", "OWNER_ROLE"]
    assert all(c.kind != "grant" or not c.key.startswith("WHITELIST") for c in plan.inner)


def test_calldata_is_one_multicall_of_the_inner_payloads():
    plan = _plan()
    assert plan.calldata[:4] == MULTICALL_SELECTOR == bytes.fromhex("ac9650d8")
    (payloads,) = abi_decode(["bytes[]"], plan.calldata[4:])
    assert list(payloads) == [c.payload for c in plan.inner]
    floors = plan.inner[0].payload
    assert floors[:4] == bytes.fromhex("1cff79cd")  # execute(address,bytes)
    (target, data) = abi_decode(["address", "bytes"], floors[4:])
    assert target == VAULT
    assert data[:4] == SET_FLOORS_SELECTOR == bytes.fromhex("67d92011")
    assert plan.inner[-1].payload[:4] == RENOUNCE_ROLE_SELECTOR == bytes.fromhex("fe0776f5")
    assert encode_grant(100, ATOMIST, 3 * 86400)[:4] == GRANT_ROLE_SELECTOR == bytes.fromhex("25c471a0")


def test_grant_below_floor_is_refused_and_not_encoded():
    raw = _raw()
    raw["roles"]["grants"][1]["execution_delay_seconds"] = 1
    problems = handoff_problems(raw, DEPLOYER)
    assert any("below the floor" in p for p in problems)
    with pytest.raises(HandoffRefused):
        _plan(raw)


def test_missing_owner_grant_is_refused_before_a_plan_exists():
    raw = _raw(grants=[
        {"role": "ATOMIST_ROLE", "account": ATOMIST, "execution_delay_seconds": 3 * 86400},
    ])
    problems = handoff_problems(raw, DEPLOYER)
    assert any("no OWNER_ROLE grant" in p for p in problems)
    with pytest.raises(HandoffRefused, match="before any transaction"):
        _plan(raw)


def test_appointed_owner_equal_to_deployer_is_refused():
    raw = _raw(override=DEPLOYER, grants=[
        {"role": "OWNER_ROLE", "account": DEPLOYER, "execution_delay_seconds": 14 * 86400},
    ])
    problems = handoff_problems(raw, DEPLOYER)
    assert any("is the deployer" in p for p in problems)


def test_grant_naming_the_deployer_is_refused_before_a_plan_exists():
    """Held roles are snapshotted before the multicall, so a grant to the
    deployer is applied and then not renounced. The reviewer reproduced this
    with GUARDIAN_ROLE: the handoff mined and the deployer kept the role.
    """
    raw = _raw()
    raw["roles"]["grants"].append(
        {"role": "GUARDIAN_ROLE", "account": DEPLOYER.lower(), "execution_delay_seconds": 0}
    )
    problems = handoff_problems(raw, DEPLOYER)
    assert any("GUARDIAN_ROLE" in p and "names the deployer" in p for p in problems)
    with pytest.raises(HandoffRefused, match="names the deployer"):
        _plan(raw)


def test_whitelist_grant_to_the_deployer_is_not_a_handoff_problem():
    """Step 10 grants WHITELIST_ROLE and the handoff renounces it, so a grant
    naming the deployer does not survive. Refusing it rejects every example
    strategy, whose whitelist entry is the anvil deployer.
    """
    raw = _raw()
    raw["roles"]["grants"].append(
        {"role": "WHITELIST_ROLE", "account": DEPLOYER.lower(), "execution_delay_seconds": 0}
    )
    assert handoff_problems(raw, DEPLOYER) == []
    assert refuse_known_signer(raw, DEPLOYER) is None
    _plan(raw)


def test_refuse_known_signer_skips_a_keyless_dry_run():
    raw = _raw()
    raw["roles"]["grants"].append({"role": "GUARDIAN_ROLE", "account": DEPLOYER, "execution_delay_seconds": 0})
    assert refuse_known_signer(raw, None) is None
    assert refuse_known_signer(raw, "0x" + "00" * 20) is None


def test_refuse_known_signer_reports_a_deployer_named_grant():
    raw = _raw()
    raw["roles"]["grants"].append({"role": "GUARDIAN_ROLE", "account": DEPLOYER.lower(), "execution_delay_seconds": 0})
    message = refuse_known_signer(raw, DEPLOYER)
    assert message is not None
    assert "before any transaction" in message
    assert "GUARDIAN_ROLE" in message and "names the deployer" in message


def test_nonzero_guardian_floor_is_refused():
    """A delayed guardian cannot updateTargetClosed (IL-8384/8394/9658). A
    matching grant delay must not make the floor acceptable.
    """
    raw = _raw(floors=[
        {"role": "GUARDIAN_ROLE", "delay_seconds": 86400},
        {"role": "OWNER_ROLE", "delay_seconds": 14 * 86400},
        {"role": "ATOMIST_ROLE", "delay_seconds": 3 * 86400},
    ])
    for grant in raw["roles"]["grants"]:
        if grant["role"] == "GUARDIAN_ROLE":
            grant["execution_delay_seconds"] = 86400
    problems = handoff_problems(raw, DEPLOYER)
    assert any("floor for GUARDIAN_ROLE" in p and "emergency pause" in p for p in problems)
    with pytest.raises(HandoffRefused, match="floor for GUARDIAN_ROLE"):
        _plan(raw)


def test_zero_guardian_floor_is_accepted():
    raw = _raw(floors=[
        {"role": "GUARDIAN_ROLE", "delay_seconds": 0},
        {"role": "OWNER_ROLE", "delay_seconds": 14 * 86400},
        {"role": "ATOMIST_ROLE", "delay_seconds": 3 * 86400},
    ])
    assert handoff_problems(raw, DEPLOYER) == []
    _plan(raw)


def test_nonzero_guardian_grant_delay_is_refused_without_a_floor():
    raw = _raw()
    for grant in raw["roles"]["grants"]:
        if grant["role"] == "GUARDIAN_ROLE":
            grant["execution_delay_seconds"] = 60
    problems = handoff_problems(raw, DEPLOYER)
    assert any("grant of GUARDIAN_ROLE" in p and "emergency pause" in p for p in problems)
    with pytest.raises(HandoffRefused, match="emergency pause"):
        _plan(raw)


def test_deployer_named_grant_is_not_a_load_time_check():
    """Load time does not know the signer. The step passes it and refuses then."""
    raw = _raw()
    raw["roles"]["grants"].append(
        {"role": "GUARDIAN_ROLE", "account": DEPLOYER, "execution_delay_seconds": 0}
    )
    assert not any("names the deployer" in p for p in handoff_problems(raw))


def test_assign_alpha_is_refused_in_mode_a_and_allowed_in_mode_b():
    problems = assign_alpha_problems(_raw())
    assert problems and "ATOMIST" in problems[0]
    mode_b = _raw()
    mode_b["vault"]["deployer_temporary_owner"] = False
    assert assign_alpha_problems(mode_b) == []


def test_mode_b_has_no_handoff_problems():
    raw = _raw()
    raw["vault"]["deployer_temporary_owner"] = False
    assert handoff_problems(raw, DEPLOYER) == []


def test_mode_a_without_override_is_refused():
    raw = _raw(override=None)
    raw["vault"]["initial_owner_override"] = None
    assert any("initial_owner_override" in p for p in handoff_problems(raw))


def test_duplicate_floor_and_unmeetable_floor_are_refused():
    raw = _raw(floors=[
        {"role": "OWNER_ROLE", "delay_seconds": 1},
        {"role": "OWNER_ROLE", "delay_seconds": 2},
    ])
    assert any("more than once" in p for p in handoff_problems(raw, DEPLOYER))
    raw = _raw(floors=[{"role": "OWNER_ROLE", "delay_seconds": UINT32_MAX + 1}])
    assert any("uint32" in p for p in handoff_problems(raw, DEPLOYER))


def test_renounce_order_puts_owner_last_and_sorts_the_rest_by_id():
    ordered = renounce_order([
        ("OWNER_ROLE", 1),
        ("FUSE_MANAGER_ROLE", 300),
        ("ATOMIST_ROLE", 100),
    ])
    assert [name for name, _rid in ordered] == ["ATOMIST_ROLE", "FUSE_MANAGER_ROLE", "OWNER_ROLE"]


def test_predicted_held_roles_follow_bootstrap_plus_owner():
    raw = _raw()
    assert predicted_held_roles(raw, DEPLOYER) == ["OWNER_ROLE", "ATOMIST_ROLE", "FUSE_MANAGER_ROLE"]
    raw["price_feeds"] = [{"asset": "0xabc"}]
    assert "PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE" in predicted_held_roles(raw, DEPLOYER)


def test_identity_args_carry_no_vault_address_and_no_calldata():
    plan = _plan()
    blob = str(plan.identity_args())
    assert VAULT not in blob
    assert "0x" + plan.calldata.hex() not in blob
    assert plan.identity_args()["calls"][0]["kind"] == "floors"
    assert plan.identity_args()["calls"][-1]["key"] == OWNER_ROLE_NAME


def test_encoding_matches_ipor_fusion_sdk():
    """The bytes we send are the bytes the pinned SDK builds. A wrapper drift
    fails here, not on a broadcast."""
    pytest.importorskip("ipor_fusion")
    from ipor_fusion.core.access import AccessManager
    from ipor_fusion.core.plasma_vault import PlasmaVault

    vault_call = PlasmaVault(VAULT).set_minimal_execution_delays_for_roles(
        [(100, 3 * 86400), (1, 14 * 86400)]
    )
    assert encode_set_floors([100, 1], [3 * 86400, 14 * 86400]) == vault_call.data
    grant = AccessManager(VAULT).grant_role(100, ATOMIST, 3 * 86400)
    assert encode_grant(100, ATOMIST, 3 * 86400) == grant.data
