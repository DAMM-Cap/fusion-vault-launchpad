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
