# 03 — The strategy file: `strategies/<name>.json` and chain contexts

The deployer reads exactly two files: the strategy JSON and the chain context it names. Nothing strategy-specific lives in code. The schema is `schema/strategy.schema.json`. Two worked examples ship: `strategies/example-usdc-aave-base.json` (single venue, instant withdrawals) and `strategies/example-wsteth-usdc-loop-base.json` (collateralised Morpho loop with a flash-loan callback handler, legacy swapper, scheduled withdrawals), each with its human spec `.md`.

## 1. Two files per strategy

| File | Purpose | Written by |
|---|---|---|
| `strategies/<name>.md` | The human spec: intent, decisions, provenance tags, sign-off. Start from `templates/strategy-spec.md`. | agent, from the human's answers |
| `strategies/<name>.json` | The machine spec the deployer executes | agent, from the `.md` |

Keep them reconciled:

```bash
python tools/spec_lint.py strategies/<name>.json     # exit 1 if the vault name/symbol in the JSON is not in the .md; warns on address mismatches
python -m deploy strategies/<name>.json               # schema + semantic checks at load, then the dry-run plan
```

## 2. Validation the loader enforces

`deploy/config.py` rejects the file at load time if:

| Rule | Error |
|---|---|
| JSON Schema violation | `jsonschema.ValidationError` |
| `fees.recipients[].split_bps` do not sum to 10000 | `split_bps must sum to 10000` |
| whitelist disabled at launch but `initial_accounts` non-empty | `whitelist disabled at launch but initial_accounts is non-empty` |
| `transferability.enabled_at_launch` without `irreversible_ack: true` | `requires irreversible_ack=true` |
| the underlying has no `price_feeds` entry | `underlying <addr> missing from price_feeds` |
| a Universal Token Swapper fuse family does not match its substrate encoding, or families are mixed on one market | `universal token swapper: …` |
| a fuse that needs a callback handler (`MorphoFlashLoanFuse`) has no matching `callback_handlers[]` entry | `callback handlers: …` |

Before a **live** broadcast, `deploy/guards.py` additionally refuses any configuration in which the signer, `vault.initial_owner_override`, a `roles.grants[].account`, a `whitelist.initial_accounts[]` entry or a `fees.recipients[].address` is one of anvil's ten default accounts.

## 3. Field reference

### `meta`

| Key | Type | Notes |
|---|---|---|
| `name` | `^[a-z0-9-]+$` | the slug; also the state file stem |
| `client` | string | organisation |
| `contact` | string | optional |
| `spec_version` | string | `v2` today |
| `spec_source` | string | path to the `.md` |
| `status` | `DRAFT` / `READY-FOR-REVIEW` / `APPROVED` / `SHIPPED` | |

### `chain`

| Key | Notes |
|---|---|
| `id` | numeric chain id (1, 8453, …) |
| `context` | file stem under `contexts/`. Shipped: `mainnet-ethereum-fusion`, `base-fusion`, `arbitrum-fusion`, `hyperevm-fusion`, `polygon-fusion`. |

### `vault`

| Key | Notes |
|---|---|
| `name`, `symbol` | ERC-20 name and symbol (symbol ≤ 11 chars) |
| `underlying` | token address; must also appear in `price_feeds` |
| `decimals` | underlying decimals (informational) |
| `total_supply_cap_underlying` | **preferred.** Human amount of the underlying, e.g. `"100000"` for 100,000 USDC. Converted at deploy using the vault's own `decimals()` (share decimals = underlying + offset). |
| `total_supply_cap` | escape hatch: raw cap in **share** units. Avoid. |
| `redemption_delay_seconds` | anti-flash-loan guard between deposit and withdraw/transfer; default 1; **immutable after clone** |
| `dao_fee_package_index` | **immutable.** Index into the factory's fee packages. Read the current packages with `getDaoFeePackage(uint256)` on the FusionFactory and confirm with the human. |
| `expected_dao_fee_package` | optional. `{management_fee, performance_fee, fee_recipient}` in factory units (10000 = 100%). When set, `01_clone` calls `cloneWithExpectedFees` and the clone reverts with `DaoFeePackageMismatch` if the factory's package at `dao_fee_package_index` differs. Omit or `null` to keep plain `clone`. A factory without the function (FusionFactory v10 and earlier) fails before sending. A business client's own packages are checked before the global ones. |
| `initial_owner_override` | the appointed **final** OWNER. `null` = the deployer. |
| `deployer_temporary_owner` | `true` (Mode A): clone under the deployer, which keeps a temporary OWNER role and runs the pipeline, then `13_mode_a_handoff` grants the final roles and renounces the deployer in one transaction. `false`/`null` (Mode B): clone under the appointed owner only; the deployer's renounce stays manual. Make it an explicit decision. |

If `deployer_temporary_owner` is `true`, `initial_owner_override` is required and must differ from the deployer, and `roles.grants` must include an `OWNER_ROLE` grant for that account. The pipeline refuses to load the file otherwise, before any transaction. A non-zero `GUARDIAN_ROLE` floor or grant delay is refused at load too: a delayed guardian cannot `updateTargetClosed`, so the emergency pause would be bricked. A grant whose account is the deployer is refused by the handoff step, once the signer is known, before any transaction: the held-roles snapshot is taken before the multicall, so that grant would survive the renounce. Step `01_clone` still warns if it is asked to clone a Mode A vault whose owner grant is missing.

### `roles`

| Key | Notes |
|---|---|
| `execution_delay_seconds` | default per-grant delay. Mode B: applied by `11_roles`. Mode A: applied by `13_mode_a_handoff`. Usually 0 at launch. A configured `0` is a real delay, not "unset". |
| `grants[]` | `{role, account, execution_delay_seconds?}`; role names as in `Roles.sol`: `OWNER_ROLE`, `GUARDIAN_ROLE`, `ATOMIST_ROLE`, `ALPHA_ROLE`, `FUSE_MANAGER_ROLE`, `PRE_HOOKS_MANAGER_ROLE`, `CLAIM_REWARDS_ROLE`, `TRANSFER_REWARDS_ROLE`, `WHITELIST_ROLE`, `CONFIG_INSTANT_WITHDRAWAL_FUSES_ROLE`, `WITHDRAW_MANAGER_REQUEST_FEE_ROLE`, `WITHDRAW_MANAGER_WITHDRAW_FEE_ROLE`, `UPDATE_MARKETS_BALANCES_ROLE`, `UPDATE_REWARDS_BALANCE_ROLE`, `PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE` |
| `minimal_execution_delays[]` | Mode A only. `{role, delay_seconds}` floors passed to `setMinimalExecutionDelaysForRoles` before the final grants. A grant delay below its floor is refused at load. Do not floor a role whose grant delay is 0 (`ALPHA_ROLE`, `WHITELIST_ROLE`, `UPDATE_MARKETS_BALANCES_ROLE`) unless that grant's delay is raised to match. Do not floor `GUARDIAN_ROLE` at all: a non-zero floor is refused, even when the grant delay matches, because it bricks the emergency pause. |

How grants are used: `01b_bootstrap_roles` grants **the deployer** every role listed here so one signer can run the pipeline. In Mode B, `11_roles` then grants the listed **accounts**. In Mode A, `11_roles` sends nothing: `13_mode_a_handoff` sets the floors, grants those accounts and renounces the deployer in one AccessManager `multicall`, `OWNER_ROLE` last. Alpha grants have to be in this list at handoff time. `--assign-alpha` is refused in Mode A, before any transaction: the handoff renounces `ATOMIST_ROLE`, which admins `ALPHA_ROLE`, so a later deployer-signed grant reverts. A late alpha is granted by the new ATOMIST holder, not the deployer. `10_whitelist` handles `WHITELIST_ROLE` from `whitelist.initial_accounts` in both modes. One account holding everything is the normal trial posture. The Guardian should still be a different account from the Owner. No grant the handoff sends may name the deployer: the snapshot of roles the deployer holds is taken before the multicall, so that grant would be applied and then not renounced. `WHITELIST_ROLE` is not one of those grants — step 10 grants it and the handoff renounces it, so a whitelist entry for the deployer does not survive.

### `fuses[]`, `balance_fuses[]`

| Key | Notes |
|---|---|
| `fuses[].name` | a `FuseWhitelist` fuse-type name (`EulerV2SupplyFuse`, `ERC20BalanceFuse`, `Erc4626SupplyFuse`, …) or a key of the context's `fuses` map; the address is **resolved on the whitelist** before any step runs (see below) and then gated |
| `fuses[].market` | optional; the market to resolve the fuse on. Needed only when the same fuse type is active on more than one of the strategy's balance-fuse markets (e.g. `Erc4626SupplyFuse` on `ERC4626_0001` and `ERC4626_0002`) |
| `balance_fuses[].market` | market name (`AAVE_V3`, `MORPHO`, `ERC20_VAULT_BALANCE`, …) resolved via the context `markets` map or the SDK's `IporFusionMarkets` |
| `balance_fuses[].fuse` | balance fuse name from the context |

**Resolution order** (`deploy/fuse_resolver.py`, run once per pipeline start): the name is mapped to a whitelist fuse type (by type name, or by the type of the context address for that key), then `getFusesByTypeAndMarketIdAndStatus(type, market, active)` is read on the chain's `FuseWhitelist`. Exactly one active address wins, even when the context lists another one (the context is a cache and goes stale when IPOR ships a new fuse version; the run prints `update the context`). Several active addresses: the context's pin is used if it is one of them, otherwise the run stops and names them. No active address: the context address is used with a warning, and the whitelist gate in `02_add_fuses` decides. Names that are neither a type name nor a context key stop the run.

Every market you act on needs a balance fuse. Include `ERC20_VAULT_BALANCE` with `ERC20BalanceFuse` in virtually every vault. The factory injects standard fuses (`BurnRequestFeeFuse`) on its own; do not list them; `02b_standard_fuses` upgrades them to the latest version from the context's `standard_fuses`.

### `substrates[]`

`{market, encoding, values}`. Encodings (`deploy/encoders/substrates.py`):

| `encoding` | `values` items | Used for |
|---|---|---|
| `address` | `"0x…"` | Aave V3 / Spark assets, ERC-4626 vaults, tracked tokens on market 7, legacy Universal Swapper |
| `morpho_market_id` | `"0x…"` (bytes32) | Morpho Blue markets |
| `raw_bytes32` | `"0x…"` (32 bytes) | anything already encoded |
| `odos_substrate` | `{"kind":"token","address"}` / `{"kind":"slippage","slippage_bps"}` | Odos swapper |
| `universal_typed_substrate` | `{"kind":"token","address"}`, `{"kind":"target","address"}`, optional one `{"kind":"slippage",…}` | `UniversalTokenSwapperFuse` / `…EthFuse` / `…V2` |
| `universal_selector_substrate` | `{"kind":"token","address"}` for every token; `{"kind":"target","target","selector"}` per allowed `(contract, function)` | `UniversalTokenSwapperWithVerificationFuse` family |
| `euler_substrate` | `{euler_vault, is_collateral, can_borrow, sub_accounts}` | Euler V2 |
| `aave_v4_substrate` | `{spoke, reserve_id, is_collateral, can_borrow}` | Aave V4 |

The **Universal Token Swapper encoding is dictated by the fuse family, not the market**. A word in the wrong layout is silently ignored by the fuse and every swap reverts. `deploy/swapper.py` enforces name → encoding at load; `--verify-only` fails on non-canonical words.

Rehearsals encode `UniversalTokenSwapperWithVerificationFuse.enter` with `deploy.encoders.verification_swapper.UniversalTokenSwapperWithVerificationFuse`. `ipor-fusion` 4.4.0 has no wrapper for it. The calldata is `enter((address,address,uint256,(address[],bytes[],uint256[],address[])))`, selector `0x44ce06fa`. There is no `minAmountOut` and no slippage substrate: the cap is immutable on the fuse. The route must deliver `tokenOut` to the fuse's `EXECUTOR`, not to the vault. The mainnet instance `0x9d147c2972195355Aa4D1c7ee6c169d46b3D31b4` (market 1202, ipor-abi `SwapFuseUniversalTokenSwapperWithVerificationV2`) was checked on 2026-12-05: that selector is in the bytecode, the other swapper `enter` selectors are not, and `SLIPPAGE_REVERSE` is 0.98e18 (a fixed 2% USD cap).

### `callback_handlers[]`

`{handler, sender, signature}`. Some fuses make an external protocol call the vault **back** in the middle of `execute()`; a Morpho flash loan calls `onMorphoFlashLoan(uint256,bytes)`. The vault only accepts such a call if a handler is registered for that `(sender, selector)` pair; otherwise it reverts `HandlerNotFound()` (`0x4bf4de4e`) on the first flash loan, after every other check has passed. Nothing else in the configuration reveals the gap, which is why the loader enforces it.

| Key | Notes |
|---|---|
| `handler` | name from the context's `callback_handlers` map (`CallbackHandlerMorpho`, …), as in the `ipor-abi` addresses file |
| `sender` | the contract that calls back: an address, or a top-level context key such as `morpho_blue` |
| `signature` | canonical callback signature, no spaces or parameter names: `onMorphoFlashLoan(uint256,bytes)` |

Required pairs live in `deploy/callbacks.py::REQUIRED_CALLBACKS`; today: `MorphoFlashLoanFuse` → `CallbackHandlerMorpho` for `morpho_blue` on `onMorphoFlashLoan(uint256,bytes)`. Step `03b_callback_handlers` writes the entries (`FUSE_MANAGER_ROLE`), skipping any the vault already routes (read from storage; the contract has no getter). `--verify-only` rebuilds the live map from `CallbackHandlerUpdated` since the clone and fails if it is not exactly the declared set: a later update overwrites, a zero handler removes, and an extra, missing, or mismatched entry is named. See `strategies/example-wsteth-usdc-loop-base.json`.

### `dependency_graph[]`

`{from, to: [...]}`: explicit extra edges only. The deployer **derives** the mandatory edges itself: every balance-fuse market except `ERC20_VAULT_BALANCE` → `ERC20_VAULT_BALANCE`. You cannot opt out of the derived edges.

### `market_limits[]`

`{market, limit}`: per-market allocation caps. Optional at launch.

### `price_feeds[]`

`{asset, feed_type, feed?, params?}`. The underlying **must** be listed.

| `feed_type` | `feed` / `params` | Behaviour |
|---|---|---|
| `prebuilt` | `feed`: a name from the context's `price_feed_factories` | registers an already-deployed feed |
| `literal` | `feed`: an aggregator address (Chainlink-compatible `latestRoundData`) | registers that address directly |
| `DualCrossReferencePriceFeedFactory` | `params.feed_a`, `params.feed_b` | deploys `A/B × B/USD` |
| `CollateralTokenOnMorphoMarketPriceFeedFactory` | `params.morpho_oracle`, `collateral_token`, `loan_token` | prices a token off a Morpho market oracle |
| `ERC4626PriceFeedFactory` | `params` per factory | `convertToAssets × underlying` |

Feeds are registered on the **vault's own** price manager, not the shared middleware. If the vault's oracle already prices an asset through the shared middleware, the step is a no-op and shows as `plan_only` in the plan/run diff. Before using a `literal` feed, read `latestRoundData()` on it and check `updatedAt` is recent; stale aggregators exist.

### `withdraw_manager`

| Key | Notes |
|---|---|
| `window_seconds` | scheduled-withdrawal window. **`0` means instant-only**: the deployer skips the call (setting 0 on-chain reverts). |
| `request_fee_bps`, `withdraw_fee_bps` | contributions burned on the request path / instant path; `null` if unset |
| `fees_managed_by` | informational |

For an instant-only vault also add a `PauseFunctionPreHook` on `request(uint256)` `0xd845a4b3` and `requestShares(uint256)` `0xfc415e9c`.

### `fees`

| Key | Notes |
|---|---|
| `tier`, `performance_bps` | informational; the on-chain tier is `vault.dao_fee_package_index` |
| `management_supplemental_bps`, `performance_supplemental_bps` | supplemental fees on top of the DAO package, paid to `recipients` |
| `recipients[]` | `{address, split_bps}` summing to 10000 |

### `instant_withdrawal.order[]`

`{fuse, params: [{encoding, value}, …]}` in queue order. `params[0]` is the amount slot filled at runtime (pass `{"encoding":"uint256","value":0}`), followed by the fuse's remaining params. Minimum counts per family are enforced (`deploy/fuses.py`). Never put a collateralised market on the queue.

### `pre_hooks[]`

`{name, selector, params}`; names resolved via the context `pre_hooks` map.

| Hook | Selector | Params |
|---|---|---|
| `ExchangeRateValidatorPreHook` | `deposit` `0x6e553f65` | `{"threshold_bps": 200}` share-price drift guard |
| `PauseFunctionPreHook` | `request` `0xd845a4b3`, `requestShares` `0xfc415e9c` | `{}` instant-only vaults |
| `UpdateBalancesPreHook` | deposit/withdraw selectors | refresh cached balances before user actions |

### `rewards`, `whitelist`, `transferability`

| Key | Notes |
|---|---|
| `rewards.enabled` | informational today; reward fuses and claim roles are configured through `fuses` and `roles` |
| `whitelist.enabled_at_launch` | `true` recommended for the trial |
| `whitelist.initial_accounts[]` | accounts granted `WHITELIST_ROLE`; must be empty if disabled |
| `transferability.enabled_at_launch` | `true` calls `enableTransferShares()`: **irreversible** |
| `transferability.irreversible_ack` | must be `true` when enabling; set only after the human acknowledged |

### `execution`

| Key | Notes |
|---|---|
| `fork_chain_id_allowlist[]` | chain ids other than `chain.id` a `--broadcast` may target (`31337` for a bare anvil). A mismatch outside the list is a **hard fail** on broadcast. |
| `gas_multiplier` | default 1.25 |
| `state_file` | `.deploy-state/<name>.json` |
| `broadcast`, `max_priority_fee_wei`, `tx_confirmations` | informational |

## 4. Chain contexts

`chain.context` (e.g. `base-fusion`) selects the vendored ipor-abi snapshot `contexts/ipor-abi/mainnet-<context>.json`, a copy of ipor-abi's `mainnet/<deployment>/addresses.json` pinned to an ipor-abi commit. Every IPOR contract address comes from there; nothing is hand-copied:

| Contract | Looked up as |
|---|---|
| FusionFactory, oracle middleware, FuseWhitelist | `IporFusionFactoryProxy`, `PriceOracleMiddlewareUsdWithRolesProxy`, `IporFusionFuseWhitelistProxy` (same keys on every chain) |
| Standard (factory-injected) fuses | `BurnRequestFeeFuse`, `BurnRequestFeeFuseV2`, oldest first, those the chain lists |
| Price-feed factories | `<name>Proxy`, e.g. `ERC4626PriceFeedFactory` → `ERC4626PriceFeedFactoryProxy` |
| Pre-hooks, callback handlers | the name itself (`ExchangeRateValidatorPreHook`, `CallbackHandlerMorpho`); the legacy names `PauseFunctionPreHook`, `UpdateBalancesPreHook`, `UpdateBalancesIgnoreDustPreHook` map to `PreHook…` keys |
| Fuses | the `FuseWhitelist` decides (below); ipor-abi under the same name, or an alias, is the fallback and cross-check |
| `morpho_blue`, `middleware_owner` (fork impersonation only) | `Morpho`, `IporFusionPriceOracleMiddlewareWithRolesOwner` |

`contexts/<ctx>.json` is **optional** (schema `schema/deploy-context.schema.json`) and holds only what cannot be derived:

| Key | Content |
|---|---|
| `public_rpc` | read-only public endpoint used by dry-runs when `RPC_URL` is unset |
| `pins{}` | a fuse or pre-hook pinned to one address, with `reason`, `checked` (date) and optional `revisit`; only when several versions are active or ipor-abi lacks the contract |
| `aliases{}` | a name strategies use → the ipor-abi key, when the name is neither a `FuseWhitelist` type nor an ipor-abi key (e.g. `MorphoFlashLoanBalanceFuse` → `BalanceFuseFlashLoanMorpho`) |
| `external_addresses{}` | third-party contracts ipor-abi does not list, with their `source` (e.g. the Aave V3 pool) |
| `tokens{}` | token symbol → address, for symbols a strategy uses (e.g. a rehearsal token holder) |
| `fuse_whitelist_gate{}` | `{skip, reason, checked}`: skip the FuseWhitelist gate on a chain whose whitelist is not populated yet (Polygon at launch). Fuses then come from ipor-abi or pins; step 02 requires code at every fuse address and verification reports the unlisted fuses as a warning. Remove it once the chain's whitelist is filled |
| `markets{}` | market ids the SDK's `IporFusionMarkets` does not know (e.g. `HYPERCORE` on HyperEVM) |
| `contracts{}`, `standard_fuses[]`, `chain_id`, `ipor_abi_deployment` | rare overrides when a chain differs from the defaults above |

How a run resolves addresses, before any step:

1. **Fuses** (`deploy/fuse_resolver.py`): the `FuseWhitelist` gives the active address for the fuse type on its market. A pin must be among the active addresses, or the run fails. Without a pin: one active address wins; several need a pin (the ipor-abi entry is used with a warning when it is one of them); none falls back to ipor-abi with a warning, and the whitelist gate decides. The report names each chosen address's ipor-abi key, or says it is not in ipor-abi.
2. **Everything else** (`deploy/address_book.py`): the chain id must match; roots, the pre-hooks and callback handlers the strategy names, feed factories and external addresses must have code; `factory.getPriceOracleMiddleware()` must equal ipor-abi's middleware; the Aave pool must equal `AaveV3PoolAddressesProvider.getPool()`. Warnings: the newest standard fuse is not active, a token's `symbol()` differs, the snapshot is older than 45 days. ipor-abi entries at the zero address mean "not on this chain".

`make check-context CONTEXT=<ctx>` (or `python tools/check_context.py --all`) prints the full table without a strategy. `make ipor-abi` refreshes the snapshots from ipor-abi `main` and prints every added, removed or changed key; review that diff before committing it, because a changed key moves every vault deployed afterwards to the new contract.

Adding a chain = a context file with its `public_rpc`, then `make ipor-abi` (vendors `mainnet-<context>`) and `make check-context CONTEXT=<context>`.
