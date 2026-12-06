"""Post-deploy sanity checks: read chain state, compare against config."""
from __future__ import annotations

import re
from decimal import Decimal

from eth_abi import decode as abi_decode
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

from ipor_fusion.core.access import AccessManager
from ipor_fusion.core.plasma_vault import PlasmaVault
from ipor_fusion.core.withdraw_manager import WithdrawManager

from deploy.encoders.feeds import build_get_source_of_asset_price, build_get_asset_price
from deploy.callbacks import (
    CALLBACK_HANDLER_UPDATED, callback_map_problems, decode_callback_handler_updated,
    live_callback_map, selector,
)
from deploy.encoders.substrates import encode_substrates, canonical_check
from deploy.fuses import classify_fuses, fuse_set_row_problems, queue_param_problems
from deploy.whitelist import read_fuse_statuses, whitelist_problems
from deploy.graph import derive_dependency_graph
from deploy.role_plan import grant_is_deferred
from deploy.roles import resolve_role_id


def recorded_deployer(state) -> str | None:
    """The EOA ``01_clone`` recorded in ``owner_model.deployer``, or None.

    Keyless ``--verify-only`` has no signer. The row must use this address, not
    the zero address the session falls back to.
    """
    for step in getattr(state, "completed_steps", None) or []:
        if getattr(step, "step", None) != "01_clone":
            continue
        notes = getattr(step, "notes", None) or {}
        deployer = (notes.get("owner_model") or {}).get("deployer")
        if deployer:
            return str(deployer)
    return None


def _audit_deployer(session, deployer: str | None) -> str | None:
    """Recorded deployer, else the session signer. A zero address is not a deployer."""
    for who in (deployer, getattr(session, "signer", None)):
        if not who:
            continue
        try:
            if int(str(who), 16) == 0:
                continue
        except ValueError:
            continue
        return str(who)
    return None


def role_grant_findings(
    grants: list[dict],
    *,
    is_member,
    deployer_temporary_owner: bool,
    deployer: str | None,
    revoked: set[tuple[int, str]] | None = None,
) -> tuple[list[str], list[str]]:
    """(ok, warn) for the ``roles.grants`` read-back.

    A Mode A grant whose account is the deployer is ``renounced by the handoff``
    only when that pair has a ``RoleRevoked`` since the clone block and the
    account no longer holds the role. Step 10 grants ``WHITELIST_ROLE`` to the
    deployer; ``13_mode_a_handoff`` renounces it. A missing deployer grant with
    no revoke, and every grant to another account, stays skipped. A grant the
    deployer still holds is present.
    """
    present = 0
    missing: list[str] = []
    deferred: list[str] = []
    renounced: list[str] = []
    deployer_l = deployer.lower() if deployer else None
    revoked_pairs = {(int(role), account.lower()) for role, account in (revoked or set())}
    for grant in grants:
        role = grant["role"]
        account = grant.get("account") or ""
        try:
            role_id = resolve_role_id(role)
            held = is_member(role, account)
        except Exception:
            # Unknown role name or RPC backend lag — not a handoff renounce.
            missing.append(role)
            continue
        if held:
            present += 1
        elif grant_is_deferred(grant):
            deferred.append(role)
        elif (
            deployer_temporary_owner
            and deployer_l
            and account.lower() == deployer_l
            and (role_id, account.lower()) in revoked_pairs
        ):
            renounced.append(role)
        else:
            missing.append(role)
    deferred_note = (
        f"; {len(deferred)} alpha role(s) deferred until --assign-alpha" if deferred else ""
    )
    oks = [f"{', '.join(renounced)} renounced by the handoff"] if renounced else []
    if not missing:
        oks.append(f"all {present} role grants present{deferred_note}")
        return oks, []
    warn = (
        f"role grants present={present}, missing={len(missing)} "
        f"({', '.join(missing)}: skipped on the signing page or not yet granted)"
        + deferred_note
    )
    return oks, [warn]



def verify(cfg, deploy_ctx, session, instance, since_block: int | None = None, deployer: str | None = None) -> dict:
    """Returns a dict report. Prints findings. Doesn't raise — caller decides."""
    report: dict = {"ok": [], "warn": [], "fail": []}

    vault_addr = instance["plasma_vault"]
    vault = PlasmaVault(vault_addr)
    access = AccessManager(instance["access_manager"])
    wm = WithdrawManager(instance["withdraw_manager"])

    def _ok(msg): report["ok"].append(msg); print(f"  ✅ {msg}")
    def _warn(msg): report["warn"].append(msg); print(f"  ⚠️  {msg}")
    def _fail(msg): report["fail"].append(msg); print(f"  ❌ {msg}")

    print("\n=== verification report ===")

    # 0. context addresses — the ipor-abi snapshot, pins and externals against this chain
    try:
        from deploy.address_book import FAIL as _AB_FAIL, WARN as _AB_WARN, ChainReader, address_rows, strategy_uses
        rows = address_rows(deploy_ctx, ChainReader(session.ctx.web3), uses=strategy_uses(cfg.raw))
        bad = [r for r in rows if r.verdict in (_AB_FAIL, _AB_WARN)]
        for r in bad:
            (_fail if r.verdict == _AB_FAIL else _warn)(f"context {r.category} {r.name} {r.address}: {r.note}")
        if not [r for r in bad if r.verdict == _AB_FAIL]:
            _ok(f"context addresses: {len(rows)} checks against ipor-abi {deploy_ctx.snapshot.commit[:10]} and the chain")
    except Exception as e:
        _warn(f"context address check could not run: {e}")

    # 1. underlying asset
    try:
        underlying = vault.underlying_asset_address().call(session.ctx)
        if underlying.lower() == cfg.raw["vault"]["underlying"].lower():
            _ok(f"underlying asset matches: {underlying}")
        else:
            _fail(f"underlying mismatch: vault={underlying} cfg={cfg.raw['vault']['underlying']}")
    except Exception as e:
        _fail(f"underlying read failed: {e}")

    # 2. fuses — declared (strategy JSON) vs on-chain, accounting for the standard
    # factory-injected fuses (e.g. BurnRequestFeeFuse) that every vault carries.
    # A declared fuse missing on-chain is a ❌; a fuse that is neither declared nor
    # standard is a ⚠️ (genuinely unexpected — surface it loudly).
    try:
        on_chain = {a.lower() for a in vault.get_fuses().call(session.ctx)}
        declared = {deploy_ctx.fuse(f["name"]).lower() for f in cfg.raw["fuses"]}
        standard = {a.lower() for a in deploy_ctx.standard_fuses()}
        missing, unexpected, injected = classify_fuses(on_chain, declared, standard)
        if not missing and not unexpected:
            note = f"fuses set matches ({len(declared)} declared"
            if injected:
                note += f" + {len(injected)} standard factory-injected"
            _ok(note + ")")
        else:
            if missing: _fail(f"missing declared fuses on-chain: {missing}")
            if unexpected: _warn(f"unexpected fuses on-chain (not declared, not standard): {unexpected}")
    except Exception as e:
        _fail(f"get_fuses failed: {e}")

    # 2b. FuseWhitelist — every fuse the vault carries must be listed + active on the
    # chain's registry (deprecated standard fuse = the s02b upgrade step is pending).
    try:
        chain_fuses = [a for a in vault.get_fuses().call(session.ctx)]
        standard = {a.lower() for a in deploy_ctx.standard_fuses()}
        statuses = read_fuse_statuses(session.ctx.web3, deploy_ctx.fuse_whitelist,
                                      [(f"fuse[{i}]", a) for i, a in enumerate(chain_fuses)])
        wl_fail, wl_warn = whitelist_problems(statuses)
        # a deprecated *standard* fuse is a pending 02b upgrade, not a broken vault
        std_dep = [x for x in wl_fail if "deprecated" in x and any(a in x.lower() for a in standard)]
        wl_fail = [x for x in wl_fail if x not in std_dep]
        for x in std_dep: _warn(f"standard fuse pending upgrade (02b): {x}")
        for x in wl_warn: _warn(f"whitelist: {x}")
        if wl_fail and deploy_ctx.whitelist_gate_skipped:
            _warn(f"FuseWhitelist gate skipped by the context ({deploy_ctx.whitelist_gate_skipped}); not listed: {wl_fail}")
        elif wl_fail:
            _fail(f"fuses NOT active on FuseWhitelist {deploy_ctx.fuse_whitelist}: {wl_fail}")
        else:
            _ok(f"all {len(statuses)} on-chain fuses listed on FuseWhitelist ({sum(s.state == 1 for s in statuses)} active)")
    except Exception as e:
        _fail(f"FuseWhitelist check failed: {e}")

    # 2c. SDK check_fuses — the vault's fuses against IPOR's Fuse Whitelist, and the
    # declared set. A missing declared fuse, an extra fuse, and a fuse that is not
    # active on the whitelist each fail and name the fuse. The one warning is the
    # factory-planted request-fee balance fuse, which has no whitelist entry and
    # which no deploy step clears.
    try:
        _check_fuses_row(cfg, deploy_ctx, session, vault, _ok, _warn, _fail)
    except Exception as e:
        _fail(f"check_fuses failed: {e}")

    # 3. withdraw window
    try:
        win = int(wm.get_withdraw_window().call(session.ctx))
        cfg_win = int(cfg.raw["withdraw_manager"]["window_seconds"])
        if cfg_win == 0:
            # Instant-only vault: window is intentionally not configured (left at
            # the factory default) and is unused — not a mismatch.
            _ok(f"withdraw_window not configured (instant-only); chain default={win}s")
        elif win == cfg_win:
            _ok(f"withdraw_window={win}s matches")
        else:
            _fail(f"withdraw_window mismatch: chain={win} cfg={cfg_win}")
    except Exception as e:
        _warn(f"withdraw_window read failed: {e}")

    # 4. roles. Read RoleGranted/RoleRevoked once. A Mode A grant whose account
    # is the deployer is renounced by the handoff only when that log has a
    # RoleRevoked for the pair. The same log feeds the deployer row below.
    role_events: list | None = None
    role_events_error: Exception | None = None
    try:
        role_events = _role_events(
            session.ctx.web3, instance["access_manager"], vault_addr, since_block,
        )
    except Exception as exc:
        role_events_error = exc
    revoked = {
        (int(event[1]), str(event[2]).lower())
        for event in role_events or []
        if event[0] == "revoked"
    }

    def _holds(role, account):
        role_id = resolve_role_id(role)
        addr = Web3.to_checksum_address(account)
        return bool(access.has_role(role_id, addr).call(session.ctx).is_member)

    temporary = bool((cfg.raw.get("vault") or {}).get("deployer_temporary_owner"))
    oks, warns = role_grant_findings(
        cfg.raw["roles"]["grants"],
        is_member=_holds,
        deployer_temporary_owner=temporary,
        deployer=_audit_deployer(session, deployer),
        revoked=revoked,
    )
    for msg in oks:
        _ok(msg)
    for msg in warns:
        _warn(msg)

    # 5. price feeds — CRITICAL HAZARD POINT.
    # Check the VAULT'S OWN oracle (the cloned price_manager that the vault prices
    # off), NOT the shared chain middleware, and via getAssetPrice (which resolves
    # own sources + global fallback) — NOT getSourceOfAssetPrice (which is empty
    # even when fallback pricing works, giving a false sense of coverage).
    # An asset that can't be priced here = a BROKEN vault (deposit/withdraw/NAV revert).
    try:
        vault_oracle = Web3.to_checksum_address(
            instance.get("price_manager")
            or vault.get_price_oracle_middleware_address().call(session.ctx)
        )
    except Exception:
        vault_oracle = deploy_ctx.price_oracle_middleware
    feed_ok = 0
    unpriceable = []
    for pf in cfg.raw["price_feeds"]:
        asset = Web3.to_checksum_address(pf["asset"])
        try:
            raw = session.ctx.call(vault_oracle, build_get_asset_price(asset))
            price, _dec = abi_decode(["uint256", "uint256"], bytes(raw))
            if price > 0:
                feed_ok += 1
            else:
                unpriceable.append(asset)
        except Exception:
            unpriceable.append(asset)
    if not unpriceable:
        _ok(f"all {feed_ok} assets price via vault oracle {vault_oracle}")
    else:
        _fail(f"UNPRICEABLE assets via vault oracle {vault_oracle}: {unpriceable} — VAULT IS BROKEN")

    # 5b. dependency balance graph — CRITICAL HAZARD POINT.
    # Derive the COMPLETE expected graph from deploy.graph — the SAME function the
    # builder (s04) uses, so the verifier and the builder cannot disagree by
    # construction. A missing edge silently corrupts NAV.
    try:
        expected = derive_dependency_graph(cfg, deploy_ctx)
        dep_missing = []
        for mid, want in expected.items():
            on_chain = set(vault.get_dependency_balance_graph(mid).call(session.ctx))
            if not want.issubset(on_chain):
                dep_missing.append(f"market {mid}->{sorted(want - on_chain)}")
        if not dep_missing:
            _ok(f"all {len(expected)} dependency-graph edges present (incl. lending->ERC20)")
        else:
            _fail(f"MISSING dependency-graph edges: {dep_missing}")
    except Exception as ex:
        _fail(f"dependency-graph check failed: {ex}")

    # 5b. instant-withdraw queue params (config-level; the on-chain entry mirrors the JSON)
    qp = queue_param_problems(cfg.raw.get("instant_withdrawal", {}).get("order", []))
    if qp:
        _fail(f"instant-withdraw queue params too short for fuse family: {qp}")
    elif cfg.raw.get("instant_withdrawal", {}).get("order"):
        _ok(f"instant-withdraw queue params satisfy every fuse family ({len(cfg.raw['instant_withdrawal']['order'])} entries)")

    # 6. substrates
    sub_ok = 0
    sub_warn = 0
    for entry in cfg.raw["substrates"]:
        market_id = deploy_ctx.market_id(entry["market"])
        try:
            on_chain = set(vault.get_market_substrates(market_id).call(session.ctx))
            expected = set(encode_substrates(entry["encoding"], entry["values"]))
            # Canonical-layout check: a word the DEPLOYED fuse would ignore is a hard
            # failure even if it matches the JSON (the JSON can be wrong too).
            bad = canonical_check(entry["encoding"], list(on_chain)) + canonical_check(entry["encoding"], list(expected))
            if bad:
                _fail(f"NON-CANONICAL {entry['encoding']} substrate(s) on market {entry['market']} ({market_id}): {sorted(set(bad))}")
                sub_warn += 1
                continue
            if expected.issubset(on_chain):
                sub_ok += 1
            else:
                sub_warn += 1
        except Exception:
            sub_warn += 1
    if sub_warn == 0:
        _ok(f"all {sub_ok} substrate sets matched (subset)")
    else:
        _warn(f"substrate mismatches: ok={sub_ok} warn={sub_warn}")

    # 6b. callback handlers — CRITICAL HAZARD POINT for flash-loan strategies.
    # The contract has no getter. Reading only the keys the strategy names misses
    # every extra handler: a second CallbackHandlerUpdated still left this row
    # green ("all 1 callback handlers registered"). Rebuild the live map from
    # those events. A later update overwrites; a zero handler removes the entry.
    # Fail on any extra, missing, or mismatched (sender, selector), and name it.
    try:
        updates = _callback_handler_updates(session.ctx.web3, vault_addr, since_block)
        live = live_callback_map(updates)
        declared = _declared_callbacks(cfg, deploy_ctx)
        problems = callback_map_problems(live, declared)
        if problems:
            for problem in problems:
                _fail(_checksum_addresses(problem))
        else:
            _ok(
                f"all {len(live)} callback handlers registered "
                f"(rebuilt from CallbackHandlerUpdated)"
            )
    except Exception as ex:
        _fail(
            "callback handler audit could not read CallbackHandlerUpdated "
            f"since the clone block: {ex}"
        )

    # 7. total supply cap — DECIMALS-SAFE check. The cap is in SHARE units
    # (underlying decimals + offset); reading it back in human underlying terms
    # catches the off-by-10^offset trap (a vault once shipped a 0.1 cbBTC cap instead of 10).
    try:
        cap = int(vault.get_total_supply_cap().call(session.ctx))
        dec_raw = session.ctx.call(
            Web3.to_checksum_address(vault_addr),
            function_signature_to_4byte_selector("decimals()"),
        )
        share_dec = int.from_bytes(bytes(dec_raw), "big")
        uncapped = (1 << 256) - 1
        human = cap / (10 ** share_dec) if share_dec else cap
        want = cfg.raw["vault"].get("total_supply_cap_underlying")
        if want not in (None, ""):
            expected = int(Decimal(str(want)) * (Decimal(10) ** share_dec))
            if cap == expected:
                _ok(f"total supply cap = {want} underlying ({cap} raw @ {share_dec} share-decimals)")
            else:
                _fail(f"cap MISMATCH: on-chain {human} underlying ({cap} raw) != expected {want} ({expected} raw)")
        elif cap == uncapped:
            _ok("total supply cap: uncapped (max uint256)")
        else:
            _ok(f"total supply cap = {human} underlying ({cap} raw @ {share_dec} share-decimals)")
    except Exception as e:
        _warn(f"total supply cap read failed: {e}")

    # 8. deployer holds no role — every holder and execution delay, rebuilt from
    # RoleGranted/RoleRevoked since the clone block. The deployer is the EOA
    # recorded at clone time (owner_model.deployer), not the keyless verify-only
    # signer. The deployer may hold a role only when the strategy grants it; after
    # a handoff the grants name other accounts, so a role the deployer still holds
    # fails. A holder the strategy does not name fails too.
    try:
        from deploy.chain_guards import format_role_table, role_row_problems, role_table
        who = _audit_deployer(session, deployer)
        if who is None:
            _fail(
                "role holder audit has no deployer: keyless --verify-only and 01_clone "
                "did not record owner_model.deployer"
            )
        else:
            if role_events_error is not None:
                raise role_events_error
            events = role_events or []
            holdings = role_table(events)
            granted: set[tuple[int, str]] = set()
            for grant in cfg.raw.get("roles", {}).get("grants", []):
                account = grant.get("account") or grant.get("address")
                if not account:
                    continue
                granted.add((resolve_role_id(grant["role"]), account.lower()))
            system = {str(v) for k, v in instance.items() if k != "initial_owner" and v}
            fails, notes = role_row_problems(
                holdings, deployer=who, granted=granted, system_contracts=system,
            )
            detail = f"role holders since clone block ({len(holdings)}): {format_role_table(holdings)}"
            deployer_addr = Web3.to_checksum_address(who)
            if fails:
                for problem in fails:
                    _fail(_checksum_addresses(f"{problem}; {detail}"))
                for note in notes:
                    _warn(f"role note: {_checksum_addresses(note)}")
            else:
                holds = any(h.account == deployer_addr.lower() for h in holdings)
                posture = (
                    f"deployer {deployer_addr} holds only roles the strategy grants"
                    if holds else f"deployer {deployer_addr} holds no role"
                )
                depositor = f"; depositors: {', '.join(notes)}" if notes else ""
                _ok(_checksum_addresses(f"{posture}; {detail}{depositor}"))
    except Exception as e:
        _fail(f"role holder audit could not read RoleGranted/RoleRevoked since the clone block: {e}")

    print(f"\nverification: {len(report['ok'])} ok, {len(report['warn'])} warn, {len(report['fail'])} fail")
    return report


def _role_events(w3, access_manager: str, vault: str, since_block: int | None = None) -> list[tuple]:
    """RoleGranted / RoleRevoked since the vault was created, in order.

    Each grant is ``("granted", role, account, execution_delay)``. Each revoke is
    ``("revoked", role, account, None)``. The delay is the uint32 in the RoleGranted
    data, the value the grant set, not a separate hasRole read.
    """
    am = Web3.to_checksum_address(access_manager)
    granted = Web3.keccak(text="RoleGranted(uint64,address,uint32,uint48,bool)").hex()
    revoked = Web3.keccak(text="RoleRevoked(uint64,address)").hex()
    granted, revoked = ("0x" + granted.removeprefix("0x"), "0x" + revoked.removeprefix("0x"))
    latest = int(w3.eth.block_number)
    lo, hi = (since_block, since_block) if since_block is not None else (0, latest)   # clone block, or search for it
    while lo < hi:
        mid = (lo + hi) // 2
        if w3.eth.get_code(am, block_identifier=mid):
            hi = mid
        else:
            lo = mid + 1
    logs, start, step = [], lo, 100_000
    while start <= latest:
        end = min(start + step - 1, latest)
        try:
            logs += w3.eth.get_logs({"address": am, "fromBlock": start, "toBlock": end, "topics": [[granted, revoked]]})
            start = end + 1
        except Exception:
            if step <= 1_000:
                raise
            step //= 4
    logs.sort(key=lambda l: (l["blockNumber"], l["logIndex"]))
    out = []
    for l in logs:
        t0 = "0x" + bytes(l["topics"][0]).hex().removeprefix("0x")
        role = int.from_bytes(bytes(l["topics"][1]), "big")
        account = "0x" + bytes(l["topics"][2])[-20:].hex()
        if t0 == granted:
            delay, _since, _new_member = abi_decode(["uint32", "uint48", "bool"], bytes(l["data"]))
            out.append(("granted", role, account, int(delay)))
        else:
            out.append(("revoked", role, account, None))
    return out


def _declared_callbacks(cfg, deploy_ctx) -> list[dict]:
    """Strategy callback entries resolved to addresses and a 4-byte selector."""
    declared = []
    for entry in cfg.raw.get("callback_handlers", []):
        signature = entry["signature"]
        declared.append({
            "handler": str(deploy_ctx.callback_handler(entry["handler"])).lower(),
            "sender": str(deploy_ctx.resolve_address(entry["sender"])).lower(),
            "selector": "0x" + selector(signature).hex(),
            "handler_name": entry["handler"],
            "sender_name": entry["sender"],
            "signature": signature,
        })
    return declared


def _callback_handler_updates(
    w3, vault: str, since_block: int | None,
) -> list[tuple[str, str, str]]:
    """CallbackHandlerUpdated on the vault since the clone, oldest first.

    The event is emitted by the vault (PlasmaVaultBase is delegatecalled).
    When `since_block` is unknown, start at the block the vault's code appears.
    """
    vault = Web3.to_checksum_address(vault)
    topic = "0x" + Web3.keccak(text=CALLBACK_HANDLER_UPDATED).hex().removeprefix("0x")
    latest = int(w3.eth.block_number)
    if since_block is None:
        lo, hi = 0, latest
        while lo < hi:
            mid = (lo + hi) // 2
            if w3.eth.get_code(vault, block_identifier=mid):
                hi = mid
            else:
                lo = mid + 1
        start_block = lo
    else:
        start_block = since_block
    logs: list = []
    start, step = start_block, 100_000
    while start <= latest:
        end = min(start + step - 1, latest)
        try:
            logs += w3.eth.get_logs({
                "address": vault, "fromBlock": start, "toBlock": end, "topics": [topic],
            })
            start = end + 1
        except Exception:
            if step <= 1_000:
                raise
            step //= 4
    logs.sort(key=lambda item: (item["blockNumber"], item["logIndex"]))
    return [decode_callback_handler_updated(item) for item in logs]


_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")


def _checksum_addresses(text: str) -> str:
    """EIP-55 every address in a row message. Comparison stays case-insensitive."""
    return _ADDR_RE.sub(lambda m: Web3.to_checksum_address(m.group(0)), text)


def _fuse_market_id(w3, fuse: str) -> int:
    """``MARKET_ID()`` on a fuse, or 0 when the address is not a fuse.

    check_fuses needs a market id to name a replacement. A planted non-fuse
    still has to be reported; market 0 only weakens the replacement hint.
    """
    selector = function_signature_to_4byte_selector("MARKET_ID()")
    try:
        raw = w3.eth.call({"to": Web3.to_checksum_address(fuse), "data": selector})
    except Exception:
        return 0
    data = bytes(raw)
    if len(data) < 32:
        return 0
    return int.from_bytes(data[:32], "big")


def _check_fuses_row(cfg, deploy_ctx, session, vault, _ok, _warn, _fail) -> None:
    """Vault fuses vs the declared set and vs IPOR's Fuse Whitelist (`check_fuses`)."""
    from ipor_fusion.fuse_whitelist import (
        FuseState, FuseWhitelist, check_fuses as sdk_check_fuses, fuse_whitelist_issues,
    )
    from ipor_fusion.types import FuseAddress, MarketId

    chain_fuses = [Web3.to_checksum_address(a) for a in vault.get_fuses().call(session.ctx)]
    declared = [deploy_ctx.fuse(f["name"]) for f in cfg.raw.get("fuses", [])]
    standard = list(deploy_ctx.standard_fuses())
    set_fails = fuse_set_row_problems(set(chain_fuses), set(declared), set(standard))

    # Balance fuses live outside getFuses(). A read failure, or a declared name
    # that does not resolve, fails the row: a warning here would let the row pass
    # while a balance fuse went unchecked.
    try:
        balance_on_chain = [
            Web3.to_checksum_address(bf.fuse) for bf in vault.read_balance_fuses(session.ctx)
        ]
    except Exception as exc:
        for msg in set_fails:
            _fail(_checksum_addresses(msg))
        _fail(f"check_fuses: could not read balance fuses ({exc})")
        return

    balance_named = []
    for bf in cfg.raw.get("balance_fuses", []):
        name = bf.get("fuse")
        try:
            balance_named.append(deploy_ctx.fuse(name))
        except Exception as exc:
            for msg in set_fails:
                _fail(_checksum_addresses(msg))
            _fail(f"check_fuses: could not resolve balance fuse {name!r}: {exc}")
            return

    checked = list(dict.fromkeys([*chain_fuses, *balance_on_chain]))
    mapping = {FuseAddress(addr): MarketId(_fuse_market_id(session.ctx.web3, addr)) for addr in checked}
    whitelist = FuseWhitelist(deploy_ctx.fuse_whitelist)
    check = sdk_check_fuses(session.ctx, whitelist, mapping)
    issues = fuse_whitelist_issues(
        check, mapping, balance_fuses=[FuseAddress(a) for a in [*balance_named, *balance_on_chain]],
    )
    # The factory plants BalanceFuseBurnRequestFee and IPOR dropped that address
    # from the whitelist. No deploy step removes it (02b upgrades action fuses
    # only), so a missing entry on this one address is a warning. Every other
    # inactive fuse, including a declared deprecated one, fails.
    factory_balance = deploy_ctx.snapshot.get("BalanceFuseBurnRequestFee")
    factory_l = factory_balance.lower() if factory_balance else None
    skipped = deploy_ctx.whitelist_gate_skipped
    by_addr = {str(addr).lower(): entry for addr, entry in check.entries.items()}
    wl_fails = []
    for issue in issues:
        entry = by_addr.get(issue.fuse.lower())
        factory_no_entry = (
            factory_l is not None
            and issue.fuse.lower() == factory_l
            and entry is not None
            and entry.state == FuseState.NOT_LISTED
        )
        if factory_no_entry:
            addr = Web3.to_checksum_address(issue.fuse)
            _warn(
                f"check_fuses: factory-planted fuse {addr} has no whitelist entry; "
                "not cleared by any step"
            )
            continue
        if skipped:
            _warn(f"check_fuses: FuseWhitelist gate skipped ({skipped}): {issue.message}")
            continue
        wl_fails.append(f"check_fuses: {issue.message}")
    if not set_fails and not wl_fails:
        active = sum(1 for entry in check.entries.values() if entry.active)
        _ok(
            f"check_fuses: {active} on-chain fuses active on FuseWhitelist "
            f"{deploy_ctx.fuse_whitelist} ({len(checked)} checked)"
        )
        return
    for msg in [*set_fails, *wl_fails]:
        _fail(_checksum_addresses(msg))
