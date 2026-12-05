"""Unit coverage for the verifier rows that a fork cannot reach cheaply."""
from types import SimpleNamespace
from pathlib import Path

from deploy.config import StrategyConfig
from deploy.context import load_context
from deploy.roles import resolve_role_id
from deploy.verification import _audit_deployer, _check_fuses_row, recorded_deployer, role_grant_findings


def test_recorded_deployer_comes_from_the_clone_notes():
    deployer = "0x" + "ab" * 20
    state = SimpleNamespace(completed_steps=[
        SimpleNamespace(step="00_other", notes={}),
        SimpleNamespace(step="01_clone", notes={"owner_model": {"deployer": deployer}}),
    ])
    assert recorded_deployer(state) == deployer
    assert recorded_deployer(SimpleNamespace(completed_steps=[])) is None


def test_audit_deployer_skips_the_keyless_zero_signer():
    zero = "0x" + "00" * 20
    recorded = "0x" + "cd" * 20
    assert _audit_deployer(SimpleNamespace(signer=zero), recorded) == recorded
    assert _audit_deployer(SimpleNamespace(signer=zero), None) is None
    assert _audit_deployer(SimpleNamespace(signer=recorded), None) == recorded


class _Call:
    def __init__(self, result):
        self._result = result

    def call(self, ctx):
        return self._result


EXTRA = "0x" + "11" * 20


class _UnreadVault:
    def get_fuses(self):
        return _Call([EXTRA])

    def read_balance_fuses(self, ctx):
        raise RuntimeError("rpc down")


class _EmptyVault:
    def get_fuses(self):
        return _Call([EXTRA])

    def read_balance_fuses(self, ctx):
        return []


def _row(cfg, vault):
    fails = []
    _check_fuses_row(
        cfg, load_context("mainnet-ethereum-fusion"), SimpleNamespace(ctx=None), vault,
        lambda msg: None, lambda msg: None, fails.append,
    )
    return fails


def test_balance_fuse_read_error_fails_closed_and_keeps_set_failures():
    cfg = StrategyConfig(raw={"fuses": [], "balance_fuses": []}, path=Path("x.json"))
    fails = _row(cfg, _UnreadVault())
    assert any("could not read balance fuses" in msg and "rpc down" in msg for msg in fails)
    assert any("extra fuse" in msg and EXTRA.lower() in msg.lower() for msg in fails)


def test_unresolved_balance_fuse_name_fails_closed_and_keeps_set_failures():
    cfg = StrategyConfig(
        raw={"fuses": [], "balance_fuses": [{"fuse": "NotARealFuse"}]},
        path=Path("x.json"),
    )
    fails = _row(cfg, _EmptyVault())
    assert any("could not resolve balance fuse" in msg and "NotARealFuse" in msg for msg in fails)
    assert any("extra fuse" in msg and EXTRA.lower() in msg.lower() for msg in fails)


DEPLOYER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
OTHER = "0x" + "ab" * 20


def test_mode_a_deployer_grant_is_renounced_not_skipped():
    """Step 10 grants WHITELIST to the deployer; the handoff renounces it.

    The absence is the handoff, not a signature skipped on the signing page.
    """
    grants = [
        {"role": "WHITELIST_ROLE", "account": DEPLOYER},
        {"role": "ATOMIST_ROLE", "account": OTHER},
    ]

    def is_member(role, account):
        return role == "ATOMIST_ROLE" and account.lower() == OTHER.lower()

    oks, warns = role_grant_findings(
        grants, is_member=is_member, deployer_temporary_owner=True, deployer=DEPLOYER.lower(),
        revoked={(resolve_role_id("WHITELIST_ROLE"), DEPLOYER.lower())},
    )
    text = " ".join(oks + warns)
    assert "WHITELIST_ROLE renounced by the handoff" in text
    assert "skipped on the signing page" not in text


def test_mode_a_grant_to_another_account_is_still_missing():
    grants = [
        {"role": "WHITELIST_ROLE", "account": DEPLOYER},
        {"role": "GUARDIAN_ROLE", "account": OTHER},
    ]
    oks, warns = role_grant_findings(
        grants, is_member=lambda role, account: False,
        deployer_temporary_owner=True, deployer=DEPLOYER,
        revoked={(resolve_role_id("WHITELIST_ROLE"), DEPLOYER.lower())},
    )
    warn = " ".join(warns)
    assert "GUARDIAN_ROLE" in warn and "skipped on the signing page" in warn
    assert "WHITELIST_ROLE" not in warn
    assert any("WHITELIST_ROLE renounced by the handoff" in msg for msg in oks)


def test_mode_b_absent_deployer_grant_is_still_skipped():
    oks, warns = role_grant_findings(
        [{"role": "WHITELIST_ROLE", "account": DEPLOYER}],
        is_member=lambda role, account: False,
        deployer_temporary_owner=False, deployer=DEPLOYER,
        revoked={(resolve_role_id("WHITELIST_ROLE"), DEPLOYER.lower())},
    )
    assert any("WHITELIST_ROLE" in msg and "skipped on the signing page" in msg for msg in warns)
    assert not any("renounced by the handoff" in msg for msg in oks)


def test_mode_a_missing_deployer_grant_without_revoke_is_still_skipped():
    oks, warns = role_grant_findings(
        [{"role": "WHITELIST_ROLE", "account": DEPLOYER}],
        is_member=lambda role, account: False,
        deployer_temporary_owner=True, deployer=DEPLOYER, revoked=set(),
    )
    assert any("WHITELIST_ROLE" in msg and "skipped on the signing page" in msg for msg in warns)
    assert not any("renounced by the handoff" in msg for msg in oks)


def test_mode_a_deployer_grant_still_held_is_present():
    oks, warns = role_grant_findings(
        [{"role": "WHITELIST_ROLE", "account": DEPLOYER}],
        is_member=lambda role, account: True,
        deployer_temporary_owner=True, deployer=DEPLOYER,
    )
    assert any("all 1 role grants present" in msg for msg in oks)
    assert not warns
    assert not any("renounced by the handoff" in msg for msg in oks)
