"""Rehearsal stage — use the vault on a local fork and prove it works.

Runs after a `--broadcast` against anvil (or on demand with `--rehearse-only`),
never against a live chain: it impersonates a token holder to fund the deployer
and grants the rehearsal roles the deployer lacks (ALPHA, WHITELIST, balance
updater). After a Mode A handoff the deployer no longer holds ATOMIST, so those
grants are signed by the appointed holder in ``roles.grants``. It then deposits,
executes every batch the strategy's rehearsal script builds,
checks the accounting after each one, and withdraws through the configured path
(instant, or request → release → withdraw for a scheduled vault).

The decisions live in `deploy/rehearsal_rules.py`; this module only reads the
chain and sends transactions. The report has the same shape as the verification
report and is written to `.deploy-state/<name>.rehearsal.json`.
"""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

from eth_abi import decode as abi_decode, encode as abi_encode
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

from ipor_fusion.core.access import AccessManager
from ipor_fusion import ERC20
from ipor_fusion.core.plasma_vault import PlasmaVault
from ipor_fusion.core.withdraw_manager import WithdrawManager

from deploy.guards import is_local_node
from deploy.rehearsal_rules import (
    RehearsalBatch,
    coverage_problems,
    deposit_problems,
    execute_problems,
    max_drift_bps,
    resolve_deposit_amount,
    withdrawal_mode,
    withdrawal_problems,
)
from deploy.role_helpers import has_role_raw, wait_for_member
from deploy.roles import resolve_role_id

ROOT = Path(__file__).resolve().parent.parent
REHEARSAL_ROLES = ("ALPHA_ROLE", "WHITELIST_ROLE", "UPDATE_MARKETS_BALANCES_ROLE")


class RehearsalError(RuntimeError):
    pass

GET_ROLE_ADMIN = function_signature_to_4byte_selector("getRoleAdmin(uint64)")
HAS_ROLE = function_signature_to_4byte_selector("hasRole(uint64,address)")


def _role_admin_id(w3, am_address: str, role_id: int) -> int:
    raw = w3.eth.call({"to": am_address, "data": GET_ROLE_ADMIN + abi_encode(["uint64"], [role_id])})
    (admin,) = abi_decode(["uint64"], raw)
    return int(admin)


def _execution_delay(w3, am_address: str, role_id: int, account: str) -> int:
    raw = w3.eth.call({
        "to": am_address,
        "data": HAS_ROLE + abi_encode(["uint64", "address"], [role_id, account]),
    })
    member, delay = abi_decode(["bool", "uint32"], raw)
    if not member:
        raise RehearsalError(f"{account} does not hold role {role_id} on {am_address}")
    return int(delay)


def _appointed_admin(cfg, w3, am_address: str, admin_id: int) -> str:
    """The ``roles.grants`` account that holds ``admin_id`` after a Mode A handoff."""
    named: list[str] = []
    for grant in cfg.raw.get("roles", {}).get("grants", []):
        role = grant.get("role")
        account = grant.get("account")
        if not isinstance(role, str) or not isinstance(account, str):
            continue
        try:
            rid = resolve_role_id(role)
        except KeyError:
            continue
        if rid != admin_id:
            continue
        account = Web3.to_checksum_address(account)
        named.append(f"{role}:{account}")
        if has_role_raw(w3, am_address, admin_id, account):
            return account
    raise RehearsalError(
        f"rehearsal needs role {admin_id} to grant roles, and the deployer no longer holds it. "
        f"roles.grants names {named or 'nobody'} for that role, and none of them hold it on the vault. "
        "The handoff renounces the deployer; name the account that holds the admin role."
    )


def grant_rehearsal_roles(cfg, session, access, w3, am_address: str, deployer: str) -> list[str]:
    """Grant the fork-only roles the rehearsal needs, and return the ones just granted.

    Mode B: the deployer still holds the admin role, so the grant is the
    deployer's own transaction. Mode A: the handoff already renounced that
    role, so the grant is signed by the appointed holder in ``roles.grants``.
    A holder whose role has an execution delay schedules the grant, waits out
    the delay, and then sends it. An immediate ``grantRole`` from a delayed
    holder reverts ``AccessManagerNotScheduled``.
    """
    granted: list[str] = []
    for role in REHEARSAL_ROLES:
        rid = resolve_role_id(role)
        if has_role_raw(w3, am_address, rid, deployer):
            continue
        admin_id = _role_admin_id(w3, am_address, rid)
        call = access.grant_role(rid, deployer, 0)
        if has_role_raw(w3, am_address, admin_id, deployer):
            call.send(session.ctx)
        else:
            holder = _appointed_admin(cfg, w3, am_address, admin_id)
            delay = _execution_delay(w3, am_address, admin_id, holder)
            if delay > 0:
                scheduled = access.schedule(am_address, call.data, 0)
                _impersonated_send(w3, holder, am_address, scheduled.data)
                _advance_time(w3, delay + 1)
            _impersonated_send(w3, holder, am_address, call.data)
        if not wait_for_member(w3, am_address, rid, deployer, timeout_s=10, poll_interval_s=0.2):
            raise RehearsalError(f"rehearsal grant of {role} to {deployer} was not visible after send")
        granted.append(role)
    return granted


# --- fork plumbing -------------------------------------------------------------------

def _rpc(w3, method, params):
    res = w3.provider.make_request(method, params)
    if "error" in res:
        raise RehearsalError(f"{method} failed: {res['error']}")
    return res.get("result")


def _impersonated_send(w3, sender: str, to: str, data: bytes, value: int = 0) -> dict:
    """Send `data` to `to` from an impersonated `sender` on anvil/hardhat."""
    _rpc(w3, "anvil_impersonateAccount", [sender])
    _rpc(w3, "anvil_setBalance", [sender, hex(10**19)])
    try:
        tx = {"from": sender, "to": to, "data": "0x" + data.hex(), "value": int(value)}
        try:   # estimate first: a pool deployment needs ~4.5M, a plain call a few 10k; a would-revert call surfaces here
            tx["gas"] = min(int(w3.eth.estimate_gas(tx) * 1.3) + 50_000, 30_000_000)
        except Exception:
            tx["gas"] = 3_000_000
        tx_hash = w3.eth.send_transaction(tx)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
    finally:
        _rpc(w3, "anvil_stopImpersonatingAccount", [sender])
    if receipt["status"] != 1:
        raise RehearsalError(f"impersonated call from {sender} to {to} reverted: {tx_hash.hex()}")
    return receipt


def _advance_time(w3, seconds: int) -> None:
    _rpc(w3, "evm_increaseTime", [int(seconds)])
    _rpc(w3, "evm_mine", [])


def _decimals(session, token: str) -> int:
    raw = session.ctx.call(Web3.to_checksum_address(token), function_signature_to_4byte_selector("decimals()"))
    return int.from_bytes(bytes(raw), "big")


def _load_script(path: str):
    p = ROOT / path
    if not p.exists():
        raise RehearsalError(f"rehearsal.script {path} not found")
    spec = importlib.util.spec_from_file_location(f"rehearsal_{p.stem}", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    if not hasattr(mod, "build_batches"):
        raise RehearsalError(f"{path} must define build_batches(env, stage) -> list[RehearsalBatch]")
    return mod


class RehearsalEnv:
    """What a rehearsal script gets: live wrappers plus the resolved numbers."""

    def __init__(self, cfg, deploy_ctx, session, instance, deposit: int):
        self.cfg, self.deploy_ctx, self.session, self.instance = cfg, deploy_ctx, session, instance
        self.ctx = session.ctx
        self.w3 = session.ctx.web3
        self.vault_address = Web3.to_checksum_address(instance["plasma_vault"])
        self.vault = PlasmaVault(self.vault_address)
        self.underlying = Web3.to_checksum_address(cfg.raw["vault"]["underlying"])
        self.deposit = deposit
        self.deployer = Web3.to_checksum_address(session.signer)

    def fuse(self, name: str):
        return self.deploy_ctx.fuse(name)

    def token(self, name: str):
        return self.deploy_ctx.token(name)

    def erc20(self, address: str) -> ERC20:
        return ERC20(Web3.to_checksum_address(address))

    def balance_of(self, token: str, account: str | None = None) -> int:
        return int(self.erc20(token).balance_of(Web3.to_checksum_address(account or self.vault_address)).call(self.ctx))

    def call(self, to: str, signature: str, args_types: list[str], args: list, out_types: list[str]):
        from eth_abi import encode as abi_encode
        data = function_signature_to_4byte_selector(signature) + abi_encode(args_types, args)
        return abi_decode(out_types, bytes(self.ctx.call(Web3.to_checksum_address(to), data)))

    def block_timestamp(self) -> int:
        return int(self.w3.eth.get_block("latest")["timestamp"])

    # --- fork-only helpers for `prepare(env)` (third-party state the strategy depends on) ---
    def impersonated_send(self, sender: str, to: str, data: bytes, value: int = 0) -> dict:
        """Send `data` to `to` as `sender` on the fork (anvil impersonation, balance topped up)."""
        return _impersonated_send(self.w3, Web3.to_checksum_address(sender), Web3.to_checksum_address(to), data, value)

    def impersonated_call(self, sender: str, to: str, signature: str, args_types: list[str], args: list, value: int = 0) -> dict:
        from eth_abi import encode as abi_encode
        data = function_signature_to_4byte_selector(signature) + abi_encode(args_types, args)
        return self.impersonated_send(sender, to, data, value)

    def deploy_contract(self, sender: str, bytecode: str | bytes, constructor_args: bytes = b"") -> str:
        """Deploy raw bytecode from an impersonated `sender`; returns the new contract address."""
        code = bytes.fromhex(bytecode[2:]) if isinstance(bytecode, str) else bytes(bytecode)
        sender = Web3.to_checksum_address(sender)
        _rpc(self.w3, "anvil_impersonateAccount", [sender])
        _rpc(self.w3, "anvil_setBalance", [sender, hex(10**19)])
        tx_hash = self.w3.eth.send_transaction({"from": sender, "data": code + constructor_args, "gas": 3_000_000})
        rcpt = self.w3.eth.wait_for_transaction_receipt(tx_hash)
        _rpc(self.w3, "anvil_stopImpersonatingAccount", [sender])
        if rcpt["status"] != 1 or not rcpt.get("contractAddress"):
            raise RehearsalError(f"contract deployment from {sender} failed: {tx_hash.hex()}")
        return Web3.to_checksum_address(rcpt["contractAddress"])

    def advance_time(self, seconds: int) -> None:
        _advance_time(self.w3, seconds)


# --- the stage -------------------------------------------------------------------------

def rehearse(cfg, deploy_ctx, session, instance, state_path: Path) -> dict:
    report: dict = {"ok": [], "warn": [], "fail": [], "observations": {}}

    def _ok(m): report["ok"].append(m); print(f"  ✅ {m}")
    def _warn(m): report["warn"].append(m); print(f"  ⚠️  {m}")
    def _fail(m): report["fail"].append(m); print(f"  ❌ {m}")

    print("\n=== rehearsal: use the vault on the fork ===")
    if not is_local_node(session.client_version):
        raise RehearsalError("rehearsal impersonates accounts and moves time; it runs only against a local fork (anvil/hardhat)")
    r = cfg.raw.get("rehearsal", {})
    w3 = session.ctx.web3
    underlying = Web3.to_checksum_address(cfg.raw["vault"]["underlying"])
    dec = _decimals(session, underlying)
    deposit = resolve_deposit_amount(cfg.raw, dec)
    env = RehearsalEnv(cfg, deploy_ctx, session, instance, deposit)
    vault, deployer = env.vault, env.deployer
    usdc = env.erc20(underlying)
    access = AccessManager(Web3.to_checksum_address(instance["access_manager"]))
    am_address = Web3.to_checksum_address(instance["access_manager"])
    markets = {bf["market"]: deploy_ctx.market_id(bf["market"]) for bf in cfg.raw["balance_fuses"]}

    # 1. roles the deployer needs only for the rehearsal (fork-only; recorded, never on a live chain).
    #    After a Mode A handoff the deployer no longer holds ATOMIST, so the grant is signed by the
    #    appointed holder. Mode B is unchanged: the deployer still holds the admin role.
    granted = grant_rehearsal_roles(cfg, session, access, w3, am_address, deployer)
    _ok(f"deployer {deployer} holds rehearsal roles (granted now: {granted or 'none'})")

    # 1b. fork preparation: third-party state the strategy depends on but does not own (a market
    #     parameter the venue's governor has not set yet, a pool that does not exist, liquidity).
    #     A rehearsal script may define prepare(env) -> list[str]; it runs once, before funding,
    #     only on the fork, and its lines go into the report so nobody mistakes them for chain state.
    mod = _load_script(r["script"]) if r.get("script") else None
    if mod is not None and hasattr(mod, "prepare"):
        prepared = list(mod.prepare(env) or [])
        report["observations"]["prepare"] = prepared
        for line in prepared:
            _warn(f"fork preparation: {line}")
        _ok(f"prepare(env) applied {len(prepared)} fork-only change(s); none of them exist on the live chain")

    # 2. fund the deployer from a token holder (impersonated on the fork)
    holder_ref = r.get("token_holder")
    if not holder_ref:
        raise RehearsalError("rehearsal.token_holder is required: an address (or context key) holding the underlying on the fork")
    holder = deploy_ctx.resolve_address(holder_ref)
    if env.balance_of(underlying, holder) < deposit:
        raise RehearsalError(f"token holder {holder} has less than {deposit} of the underlying at this block; pick another")
    _impersonated_send(w3, holder, underlying, usdc.transfer(deployer, deposit).data)
    _ok(f"funded deployer with {deposit / 10**dec:g} underlying from {holder_ref}")

    # 3. deposit
    nav0 = int(vault.total_assets().call(session.ctx))
    shares0 = int(vault.balance_of(deployer).call(session.ctx))
    usdc.approve(env.vault_address, deposit).send(session.ctx)
    vault.deposit(deposit, deployer).send(session.ctx)
    nav1 = int(vault.total_assets().call(session.ctx))
    shares1 = int(vault.balance_of(deployer).call(session.ctx))
    report["observations"]["deposit"] = {"amount": deposit, "nav_before": nav0, "nav_after": nav1, "shares": shares1 - shares0}
    for p in deposit_problems(deposit, nav0, nav1, shares1 - shares0):
        _fail(p)
    if not deposit_problems(deposit, nav0, nav1, shares1 - shares0):
        _ok(f"deposit credited 1:1 (totalAssets {nav0} -> {nav1}, shares minted {shares1 - shares0})")

    # 4. execute the strategy batches from the script, checking the accounting after each
    batches: list[RehearsalBatch] = []
    if mod is not None:
        batches = list(mod.build_batches(env, "open"))
    else:
        _warn("no rehearsal.script: no fuse is executed; only deposit and withdrawal are rehearsed")
    for p in coverage_problems(cfg.raw, batches):
        _fail(p)
    if batches and not coverage_problems(cfg.raw, batches):
        _ok(f"every declared fuse is exercised by the {len(batches)} batch(es): {sorted({n for b in batches for n in b.exercises})}")

    drift_limit = max_drift_bps(cfg.raw)
    nav_prev = nav1
    for b in batches:
        vault.execute(b.actions).send(session.ctx)
        nav_cached = int(vault.total_assets().call(session.ctx))
        vault.update_markets_balances(list(markets.values())).send(session.ctx)
        nav_fresh = int(vault.total_assets().call(session.ctx))
        values = {name: int(vault.total_assets_in_market(mid).call(session.ctx)) for name, mid in markets.items()}
        idle = env.balance_of(underlying)
        report["observations"][f"execute:{b.label}"] = {"nav_before": nav_prev, "nav_cached": nav_cached, "nav_fresh": nav_fresh,
                                                         "idle_underlying": idle, "markets": values, "exercises": b.exercises}
        probs = execute_problems(b.label, nav_prev, nav_cached, nav_fresh, values, drift_limit)
        for p in probs:
            _fail(p)
        if not probs:
            drift = (nav_cached - nav_prev) * 10_000 / nav_prev if nav_prev else 0
            _ok(f"execute '{b.label}': totalAssets {nav_prev} -> {nav_fresh} ({drift:+.1f} bps), cached == refreshed, "
                f"markets {{{', '.join(f'{k}: {v}' for k, v in values.items())}}}, idle {idle}")
        nav_prev = nav_fresh

    # 5. unwind (optional; a leveraged vault must free the underlying before it can pay a withdrawal)
    if mod is not None:
        unwind = list(mod.build_batches(env, "unwind"))
        for b in unwind:
            vault.execute(b.actions).send(session.ctx)
            vault.update_markets_balances(list(markets.values())).send(session.ctx)
            nav_fresh = int(vault.total_assets().call(session.ctx))
            probs = execute_problems(b.label, nav_prev, int(vault.total_assets().call(session.ctx)), nav_fresh,
                                     {n: int(vault.total_assets_in_market(m).call(session.ctx)) for n, m in markets.items()}, drift_limit)
            for p in probs:
                _fail(p)
            if not probs:
                _ok(f"execute '{b.label}': totalAssets {nav_prev} -> {nav_fresh}, idle {env.balance_of(underlying)}")
            nav_prev = nav_fresh

    # 6. withdraw through the configured path
    mode = withdrawal_mode(cfg.raw)
    nav_before_w = int(vault.total_assets().call(session.ctx))
    bal_before = env.balance_of(underlying, deployer)
    if mode == "instant":
        want = min(deposit // 2, int(vault.max_withdraw(deployer).call(session.ctx)))
        if want <= 0:
            _fail("nothing is instantly withdrawable: no idle underlying and no instant-withdrawal fuse can free any")
        else:
            vault.withdraw(want, deployer, deployer).send(session.ctx)
    else:
        # Scheduled path, as the SDK walks it (tests/test_simulate_release_funds.py, shares variant):
        # requestShares -> time passes -> ALPHA releaseFunds(timestamp, shares) -> redeemFromRequest.
        wm = WithdrawManager(Web3.to_checksum_address(instance["withdraw_manager"]))
        shares = int(vault.balance_of(deployer).call(session.ctx)) // 2
        wm.request_shares(shares).send(session.ctx)
        _advance_time(w3, 3600)
        wm.release_funds(timestamp=env.block_timestamp() - 1, shares=shares).send(session.ctx)
        _advance_time(w3, 60)
        want = int(vault.convert_to_assets(shares).call(session.ctx))
        vault.redeem_from_request(shares, deployer, deployer).send(session.ctx)
    if want > 0:
        paid = env.balance_of(underlying, deployer) - bal_before
        nav_after_w = int(vault.total_assets().call(session.ctx))
        report["observations"]["withdrawal"] = {"mode": mode, "requested": want, "paid": paid, "nav_before": nav_before_w, "nav_after": nav_after_w}
        probs = withdrawal_problems(want, paid, nav_before_w, nav_after_w)
        for p in probs:
            _fail(p)
        if not probs:
            _ok(f"{mode} withdrawal paid {paid} of {want} requested; totalAssets {nav_before_w} -> {nav_after_w}")

    print(f"\nrehearsal: {len(report['ok'])} ok, {len(report['warn'])} warn, {len(report['fail'])} fail")
    out = state_path.with_name(f"{state_path.stem}.rehearsal.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({**report, "generated_at": int(time.time()), "vault": env.vault_address}, indent=2, default=str))
    print(f"Wrote rehearsal report: {out}")
    return report
