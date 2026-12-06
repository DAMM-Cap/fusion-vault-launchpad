# 06 — Troubleshooting

Symptoms first, then cause and fix.

## Setup and environment

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: ipor_fusion` | SDK not installed in the active venv | `source .venv/bin/activate && pip install -r requirements-dev.txt` |
| `ModuleNotFoundError: ipor_fusion.core.fusion_factory` | an old SDK version | `pip install -r requirements.txt`; the pipeline is tested against the exact version pinned there |
| `TypeError: PlasmaVault.__init__() takes 2 positional arguments but 3 were given` (or `AccessManager`, `WithdrawManager`, `FusionFactory`, `ERC20`) | an SDK 4.x install running code written for 3.x: 4.0 made the contract wrappers context-free (`PlasmaVault(address)`, then `.send(ctx)` / `.call(ctx)`) | `pip install -r requirements.txt`; after changing the SDK pin, run `python tools/sdk_smoke.py` |
| `RPC not reachable: …` | wrong `RPC_URL`, anvil not running, wrong port | `lsof -i :<port>`, `cast chain-id --rpc-url …` |
| `RPC_URL not set — a --broadcast needs an explicit endpoint` | broadcast without `RPC_URL` | set it to the anvil URL (rehearsal) or your private RPC (live) |
| `DEPLOYER_PRIVATE_KEY not set — required for --broadcast` | no key in `.env` or the shell | the human adds it to `.env`; simulation does not need it |
| `chain_id mismatch on --broadcast: live RPC reports 1, strategy targets 8453` | RPC points at the wrong chain, or a bare anvil id is not allow-listed | fix `RPC_URL`, or add the id to `execution.fork_chain_id_allowlist` |
| `Broadcast against a LIVE node … requires --i-understand-this-is-live` | the node is not anvil/hardhat | for a rehearsal, point `RPC_URL` at anvil; for a live run, pass the flag after the human's yes |
| `Refusing to broadcast to a live chain: … well-known test account` | placeholder addresses left in the file | replace every anvil default account with real addresses |
| A public RPC returns 403 or rate-limits | provider policy | use another public endpoint for reads, a private one for writes |
| First tx on the fork fails: `Fork Error: … 403 … Archive requests require a personal token` | the fork source refuses archive reads | restart anvil with `--fork-url https://mainnet.base.org` (Base) or a private RPC |
| `plan_diff` reports every `01b_bootstrap_roles` grant as `run_only` | the dry-run and the rehearsal ran with a different signer | harmless in older versions; fixed by excluding the signer from the action identity. Update the repo. |

## Strategy JSON

| Symptom | Cause | Fix |
|---|---|---|
| `FileNotFoundError: …/contexts/<name>.json` | `chain.context` does not match a file stem | shipped: `mainnet-ethereum-fusion`, `base-fusion`, `arbitrum-fusion`, `hyperevm-fusion`, `polygon-fusion` |
| `fuse '<Name>' missing from context '<ctx>'` | the context cache lags the on-chain whitelist, or a misspelling | confirm with `getFusesByMarketId`; add the fuse to the context; do **not** substitute another fuse |
| `underlying <addr> missing from price_feeds` | loader rule | add a `prebuilt` / `literal` / factory entry for the underlying |
| `fees.recipients split_bps must sum to 10000` | arithmetic | fix the splits |
| `transferability.enabled_at_launch requires irreversible_ack=true` | safety rule | set the ack only after the human accepted irreversibility |
| `universal token swapper: …` | fuse family ≠ substrate encoding, or mixed families on one market | one family per market; typed → `universal_typed_substrate`, WithVerification → `universal_selector_substrate`, legacy → `address` |
| `callback handlers: MorphoFlashLoanFuse needs callback_handlers entry …` | a flash-loan fuse is declared without the handler that routes its callback | add the entry the message spells out (`docs/03-strategy-json.md` → `callback_handlers[]`) and make sure the context has the handler address |
| `callback handler '<Name>' missing from context` | the context has no `callback_handlers` map, or the name differs from `ipor-abi` | add it from `mainnet/<deployment>/addresses.json` |
| `spec-lint … ❌ vault.name … not found in markdown` | the `.md` and `.json` drifted | align name and symbol in both |
| `instant-withdraw queue params too short for fuse family` | missing params in `instant_withdrawal.order[]` | see `deploy/fuses.py::QUEUE_MIN_PARAMS` |

## Deploy pipeline

| Symptom | Cause | Fix |
|---|---|---|
| `Config drift detected (state=… current=…)` | the JSON changed after a run wrote state | if nothing real was broadcast: `--force-restart`; if it was: revert the JSON to what deployed, or reconcile the hash deliberately |
| `01_clone already cloned at … — skipping` on a first live run | stale state from a rehearsal | delete `.deploy-state/<name>.json` or pass `--force-restart` **before** the first live broadcast |
| `does not expose cloneWithExpectedFees` | `vault.expected_dao_fee_package` is set and the factory is older than v11, or its implementation could not be read | omit the field to use plain `clone`, or point the context at a FusionFactory v11+ |
| `DaoFeePackageMismatch` | the package at `dao_fee_package_index` does not match `expected_dao_fee_package` (a business client's own list is checked before the global one) | re-read `getBusinessClientFeePackages(deployer)` and update the field, or omit it |
| Every step "succeeds" instantly, nothing on-chain | same as above | same fix; then verify the vault actually exists at the recorded address |
| `01b: failed to grant […]` | role admin not yet held by the deployer (RPC propagation) | re-run with `--from-step 2 --broadcast …` |
| `execution.gas_multiplier must be > 0` | the strategy set a zero, negative, or non-numeric multiplier | set a positive `execution.gas_multiplier`, or omit the key to use the signer's 1.25 default; nothing was signed |
| `chain N allows … signed bytes per transaction; one call (…) would be …` or `… gas per transaction … cannot be batched` | one recorded call alone is above the chain's per-transaction cap, or above `cap / gas_multiplier` (`deploy/tx_limits.py`, see 04-deploy §5b) | split that action in the strategy (fewer substrates or entries per call), or lower `gas_multiplier`; nothing was signed |
| `05_price_feeds` `CRITICAL HAZARD: assets unpriceable via vault oracle` | a valued asset has no source on the vault's own oracle and no fallback | fix the `price_feeds` entry (check the feed is live with `latestRoundData()`), re-run `--only-step 9` |
| `WithdrawWindowLengthCannotBeZero` | attempted to set window 0 | leave `window_seconds: 0`; the deployer skips the call for instant-only |
| Verification: `MISSING dependency-graph edges` | graph written incompletely | re-run `--only-step 8` |
| Verification: `missing callback handler`, or the Alpha's first flash loan reverts `HandlerNotFound()` `0x4bf4de4e` | `updateCallbackHandler` was never sent for that `(sender, selector)`, or a later update cleared it | add / fix the `callback_handlers[]` entry, re-run `--only-step 7 --broadcast …`, then `--verify-only` |
| Verification: `extra callback handler` or `mismatched callback handler` | a handler is registered for a `(sender, selector)` the strategy does not declare, or the handler address differs | clear it with `updateCallbackHandler(address(0), sender, selector)`, or add the intended entry to `callback_handlers[]`, then `--verify-only` |
| Verification: `NON-CANONICAL … substrate` | words in a layout the fuse does not read | re-encode with the right encoding; re-grant |
| Verification: `cap MISMATCH` | cap set in underlying decimals | use `total_supply_cap_underlying`; re-run `--only-step 3` |
| Verification: `unexpected fuses on-chain` | a fuse present that is neither declared nor standard | investigate; if it is a newer standard fuse, add it to the context's `standard_fuses` |
| `--rehearse` refuses: `runs only against a local fork` | `RPC_URL` points at a live node | rehearse against anvil; the stage impersonates accounts and moves time |
| Rehearsal: `rehearsal.token_holder is required` or `has less than … of the underlying` | no holder configured, or it is short at this block | pick a contract or account holding plenty of the underlying (read `balanceOf` on the fork) and set `rehearsal.token_holder` |
| Rehearsal: `declared but never executed on the fork` | a fuse has no batch in the rehearsal script | add a batch that uses it, or list it under `rehearsal.allow_unexercised` with a reason in the `.md` |
| Rehearsal: `totalAssets moved up … counted twice` | a market is valued by two balance fuses, or a token is both idle and in a market | check `balance_fuses` and the `ERC20_VAULT_BALANCE` substrates |
| Rehearsal: `cached totalAssets != refreshed` | the dependency graph misses an edge for a market the batch touched | add the edge under `dependency_graph`, re-run `--only-step 8` |
| Rehearsal execute reverts `UniversalTokenSwapperFuseSlippageFail()` `0xda648573` | the swap's USD out/in is below the fuse's immutable `SLIPPAGE_REVERSE` (0.98e18, a 2% cap, on the Base legacy fuse `0xdBc5…3807`; read 2026-12-05). Not an ABI mismatch: that fuse only has the LEGACY enter selector `0x950ca9fa`, and the example encodes it. The gap is the pool execution price versus the vault oracle, and it moves with Base state. Filed upstream: IPOR-Labs/fusion-vault-launchpad#19 | size the loop from `env.deposit`; quote the path against the vault oracle and stay inside 2%; start a fresh fork |
| Rehearsal execute on `UniversalTokenSwapperWithVerificationFuse` reverts, or the calldata selector is not `0x44ce06fa` | the plain `UniversalTokenSwapperFuse` ABI was used. Its selectors (`0x950ca9fa`, `0xc674d752`, `0x3b2607a8`) are absent from the mainnet instance `0x9d147c2972195355Aa4D1c7ee6c169d46b3D31b4` (bytecode, 2026-12-05). A route that pays `tokenOut` to the vault, or whose USD out/in is below the immutable 2% cap, reverts the same `SlippageFail` | encode with `UniversalTokenSwapperWithVerificationFuse.enter` (`deploy/encoders/verification_swapper.py`). Recipient must be the fuse's `EXECUTOR`. The cap is `SLIPPAGE_REVERSE` 0.98e18 and is not a substrate |
| Rehearsal: `totalAssets moved down … bps (limit 100)` on the loop example after a successful swap | a 2.5x loop turns a sub-2% oracle gap into several hundred bps of equity. On a clean Base fork at block 66,484,500 the 25,000 USDC clip was 15.451410797247151287 wstETH, 157.6 bps under the vault oracle and 394.1 bps of the 10,000 USDC deposit; the Morpho balance fuse did value the position. A 1,000 USDC clip is 46.8 bps (117 bps of equity at 2.5x, still over the limit); a 100 USDC clip is 26.2 bps (66 bps of equity). Same upstream issue as the row above | raise `rehearsal.max_nav_drift_bps` to cover notional × gap, or shrink the loop. The same gap, when it exceeds 2%, is the `SlippageFail` row above |
| Rehearsal withdrawal reverts on `request(uint256)` | the deployed WithdrawManager is shares-based | the stage uses `requestShares` → `releaseFunds(timestamp, shares)` → `redeemFromRequest`; update the repo |
| `Refusing to broadcast to a live chain: signoff.… is not true` | a sign-off acknowledgement is missing | collect it from the human in their own words (`docs/05-human-in-the-loop.md` §4) and set the flag |
| `plan_diff` reports `run_only` | the broadcast did something the plan did not declare | stop; compare artifacts; usually a config change between dry-run and broadcast |
| `check_fuses: extra fuse …`, `… is not in the Fuse Whitelist`, or `… is deprecated` | a fuse was added that the strategy does not declare, or it is not an active whitelist entry. A deprecated whitelisted fuse fails this row | remove it, or declare an active whitelisted fuse and add that address |
| `check_fuses: factory-planted fuse 0x1Da8ba6A01084bb9446C40A548d038a6eF87526F has no whitelist entry` | the factory plants `BalanceFuseBurnRequestFee` and no deploy step removes it | a warning, not a failure. Not cleared by any step, including `02b` |
| `check_fuses: missing declared fuse` | the strategy names a fuse `getFuses()` does not return | re-run the fuse step, or drop the name from the strategy |
| `deployer … still holds` | the grants name other accounts and the deployer has not renounced that role | grant the role to the account the strategy names, then renounce it. A strategy that still grants the role to the deployer does not trip this row |
| `unexpected role holder` | an account outside the strategy, the vault's own contracts and the IPOR DAO role holds a role | revoke it. A `WHITELIST` depositor is a note, not a failure |

## Data

| Symptom | Cause | Fix |
|---|---|---|
| A `literal` feed prices but `updatedAt` is months old | stale or deprecated aggregator | pick the current aggregator from the oracle provider's official address list and verify `updatedAt` on-chain |
| A context address contradicts `ipor-abi` | the context is stale | `ipor-abi` wins; propose the context update with the source |
