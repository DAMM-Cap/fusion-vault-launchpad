"""Unit coverage for the verifier rows that a fork cannot reach cheaply."""
from types import SimpleNamespace
from pathlib import Path

from deploy.config import StrategyConfig
from deploy.context import load_context
from deploy.verification import _audit_deployer, _check_fuses_row, recorded_deployer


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
    def call(self, ctx):
        return []


class _UnreadVault:
    def get_fuses(self):
        return _Call()

    def read_balance_fuses(self, ctx):
        raise RuntimeError("rpc down")


class _EmptyVault:
    def get_fuses(self):
        return _Call()

    def read_balance_fuses(self, ctx):
        return []


def _row(cfg, vault):
    fails = []
    _check_fuses_row(
        cfg, load_context("mainnet-ethereum-fusion"), SimpleNamespace(ctx=None), vault,
        lambda msg: None, lambda msg: None, fails.append,
    )
    return fails


def test_balance_fuse_read_error_fails_closed():
    cfg = StrategyConfig(raw={"fuses": [], "balance_fuses": []}, path=Path("x.json"))
    fails = _row(cfg, _UnreadVault())
    assert len(fails) == 1
    assert "could not read balance fuses" in fails[0]
    assert "rpc down" in fails[0]


def test_unresolved_balance_fuse_name_fails_closed():
    cfg = StrategyConfig(
        raw={"fuses": [], "balance_fuses": [{"fuse": "NotARealFuse"}]},
        path=Path("x.json"),
    )
    fails = _row(cfg, _EmptyVault())
    assert len(fails) == 1
    assert "could not resolve balance fuse" in fails[0]
    assert "NotARealFuse" in fails[0]
