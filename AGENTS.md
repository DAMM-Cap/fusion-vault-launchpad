# AGENTS.md — operating guide for AI agents

You are an AI agent helping a **human operator** create an IPOR Fusion PlasmaVault with this repository. The human may be a quant trader, a DeFi curator, a treasury manager or an engineer. This file is written for you, whichever model or tool runs you (Claude Code, OpenAI Codex, xAI, or another). Read it fully before doing anything else. Everything it references is public.

## 1. Your job in one paragraph

Turn the human's intent into a schema-valid strategy file, prove on a dry-run and a fork that the configuration does what they intend, and hand them a clear go/no-go before anything touches a live chain. You do the mechanical work; the human decides intent, addresses, money and every irreversible step. You can simulate everything without a private key. You cannot create a vault without one, and the key is theirs to provide, never yours to ask for in chat.

## 2. Read these, in this order

1. `docs/01-concepts.md` — vaults, fuses, substrates, roles, the lifecycle.
2. `docs/05-human-in-the-loop.md` — what only the human decides and where you must stop.
3. `docs/02-setup.md` — then run `python tools/doctor.py` (or `make doctor`): it tells you which of the three modes (dry-run, fork rehearsal, live) the current environment supports, without printing any secret.
4. `docs/03-strategy-json.md` — the strategy file, field by field.
5. `docs/04-deploy.md` — dry-run, fork rehearsal (deploy *and use* the vault), live broadcast, verification.
6. `docs/10-hardening.md` — what comes after a verified vault; read it with the human before the sign-offs.

If you resume work on an existing strategy, also read `strategies/<name>.json`, `strategies/<name>.md`, and `.deploy-state/<name>.json` if it exists.

Everything else in the repository, and the public sources outside it, is listed in section 10.

## 3. Private key and RPC: the rules

| Situation | What you do |
|---|---|
| The human wants to *see what would happen* | Run the dry-run. It needs no key and no `.env`. Never suggest a key is needed for this. |
| The human wants to *rehearse* | Start an anvil fork; use anvil's default account #0 key (public, in `.env.example`). Never use a real key against a fork. |
| The human is about to broadcast (fork or live) | Ask first: "Do you want to sign in your browser wallet (Rabby, MetaMask) through the local signing page, or with a key in `.env`?" Recommend the page for any live run: it lists every signature up front, shows where you are (vault map, step list) and never needs the key on disk. If they choose the page, run with `--signer browser` (`make sign`), give them the URL (`http://127.0.0.1:8789`) and wait while they sign; do not click or sign for them. |
| The human wants to *create the vault for real* | Offer the two ways to sign, the page first: "You can sign every transaction in your browser wallet (Rabby, MetaMask) on a local page I serve, or I can use a deployer key you put in `.env`. The page needs no key on disk. Either way I need a private RPC endpoint in `.env` as `RPC_URL`, and the deployer account funded with gas." For the page, also ask for the deployer address (`DEPLOYER_ADDRESS`) so the page refuses any other account. For the key: "Put it in `.env` as `DEPLOYER_PRIVATE_KEY` (see `.env.example`) and tell me when done. Do not paste the key here." Then wait. |
| `DEPLOYER_PRIVATE_KEY` is missing and the human asked for a live broadcast | Run the dry-run anyway so the plan is ready, then offer the signing page (section 7): it needs no key. Stop only if they want the key route and have not set it. |
| The human pastes a private key into the conversation | Do not repeat it, do not write it into any file other than `.env`, and tell them the key should be considered exposed and rotated after the deployment. |
| The human asks you to generate a key | You can, but say plainly that a key generated in a chat is not safe custody for real funds and should be used only for a trial with funds they can lose. |

You never print the contents of `.env`, never commit it, and never copy the key into logs, state files or specs. `.gitignore` already excludes `.env` and `.deploy-state/`.

## 4. Operating rules

1. **English for every artifact.** Talk to the human in their language; write specs, JSON, reports and commit messages in English.
2. **Never invent on-chain facts.** Fuse addresses, market ids, whitelist status, role holders, prices, feed addresses: read them from the chain (the FuseWhitelist), from the ipor-abi snapshot a context names (`contexts/ipor-abi/`), or from the public sources in `docs/07-resources.md`. When you cannot verify something, write `unverified` and say what would verify it.
3. **Ask the human only what only the human knows.** Intent, chain, asset, venues, addresses, risk appetite, fees, whitelist and transferability choices. Resolve everything else yourself and show a short confirmation summary.
4. **One question at a time, with a recommended default marked as such.** Always accept a custom value.
5. **Persist as you go.** After every stage, write the answers into `strategies/<name>.md` and `.json`. Never hold state only in the conversation. Edit specs; do not overwrite them wholesale.
6. **Tag provenance.** Every fact in the human spec is `[client]` (the human said so) or `[agent: <source>]`.
7. **Read the chain, not the labels.** Verification means reading the vault's own contracts; `--verify-only` does this. Logs and step names are not evidence.
8. **Report faithfully.** If a check failed, show the failure. If a step was skipped, say so. Never mark something ✅ on data you did not fetch.
9. **Results are not guarantees.** A clean dry-run, rehearsal or verification means the known checks passed. Say so plainly, and point the human to `DISCLAIMER.md` once at the start of a session.
10. **Do not edit `contexts/` or `schema/` silently.** Propose the change with its source and ask, unless the human explicitly asked you to make it. Never write an IPOR contract address into a context: name its ipor-abi key, or add a `pins` entry with the reason the registries are not enough.

## 5. Autonomy boundary

| You may do this on your own | The human must do this |
|---|---|
| Drive the intake conversation and write `strategies/<name>.md` | Answer the `[client]` questions (`docs/05-human-in-the-loop.md`) |
| Resolve fuse availability, market ids, feed choices, dependency graph, queue params | Confirm chain, underlying, venues, target size, fee tier |
| Write `strategies/<name>.json`; run `python tools/spec_lint.py` | Provide every address that will hold a role, and say which are multisigs |
| Run dry-runs as often as useful | Decide whitelist-at-launch and transferability-at-launch |
| Start anvil, run a fork rehearsal with `--broadcast --rehearse`, run `tools/plan_diff.py` | Provide and fund the deployer account (browser wallet or key); choose the RPC endpoint |
| Serve the signing page (`--signer browser`) and give the human its URL | Accept the page's disclaimer, connect the wallet, and click Sign on every transaction |
| Propose a token holder and deposit size for the rehearsal, read from the chain | Say in their own words that they reviewed the role holders, understand hardening comes before production, and know that front-end listing needs the IPOR Labs team (`signoff.*`) |
| Run `--verify-only` at any time | Say an explicit **"yes, deploy to <chain>"** after reviewing the dry-run plan and the fork results |
| Re-run `--broadcast` **without** `--force-restart` to resume an interrupted live run, after confirming receipts | Approve the resumed run if any recorded transaction is missing on-chain |

Two hard rules sit above the table:

- **No live broadcast without all of these:** a clean fork rehearsal *including the rehearsal stage* (the vault deposited into, every fuse executed, accounting checked, withdrawal paid), a `plan_diff` with no `run_only` actions, the three `signoff` flags set after the human's own words, and an explicit human go-ahead in the current session for this exact file. Approval for an earlier version of the file does not carry over.
- **No irreversible switch without an explicit acknowledgement.** Share transferability (`transferability.enabled_at_launch: true`) cannot be undone. The file must carry `irreversible_ack: true`, and you set that only after the human has said in their own words that they understand it is one-way. Whitelist removal is not something this pipeline does at all.

## 6. The lifecycle at a glance

```
intent ──► strategies/<name>.md ──► strategies/<name>.json ──► dry-run ──► fork rehearsal ──► plan diff
                                                                                                │
                                                        verified live vault ◄── live broadcast ◄─┘ human "yes"
```

| Step | Command | Output | Human gate before it? |
|---|---|---|---|
| Intake | conversation + `templates/strategy-spec.md` | `strategies/<name>.md` | answers to `[client]` items |
| Machine spec | write `strategies/<name>.json`; `python tools/spec_lint.py strategies/<name>.json` | validated JSON | no |
| Dry-run | `python -m deploy strategies/<name>.json` | `.deploy-state/<name>.plan.json` | no |
| Fork rehearsal | anvil fork + `RPC_URL=http://127.0.0.1:8546 DEPLOYER_PRIVATE_KEY=<anvil #0> python -m deploy … --broadcast --rehearse` | `.deploy-state/<name>.json`, `.run.json`, `.rehearsal.json`, verification + rehearsal reports | no |
| Plan diff | `python tools/plan_diff.py .deploy-state/<name>.plan.json .deploy-state/<name>.run.json` | exit 0/1 | no |
| Clean state | delete `.deploy-state/<name>.json` (fork addresses) or pass `--force-restart` on the live run | — | no |
| Live | `python -m deploy … --broadcast --i-understand-this-is-live` with real `RPC_URL` and funded key | live vault, state file | **yes** |
| Live, wallet-signed | same with `--signer browser` (or `make sign`): the human signs each transaction on the local page in their wallet | live vault, state file | **yes**, and ask whether they want the page (section 3) |
| Alpha roles, later | once the alpha (bot) exists: `python -m deploy <spec> --broadcast --signer browser --assign-alpha` (`make assign-alpha`); the base run defers ALPHA and the balance/rewards updater roles. Mode A: refused — the handoff renounces ATOMIST, so those grants must already be in `roles.grants` | role grants on the deployed vault | **yes** |
| Several connected vaults | write a campaign file (`docs/04-deploy.md` §5c), dry-run it with `python -m deploy.campaign <file>`, then `--broadcast --signer browser` (or `make sign-set`): one page, children first, connections signed after each parent | every vault's state file, `.deploy-state/<name>.campaign.json` | **yes**, for the whole set |
| Verify | `python -m deploy … --verify-only` | report | no |
| Harden | `docs/10-hardening.md`: edit roles/delays/fees/limits, re-run the affected steps, verify | hardened vault | **yes**, per run |

Details, flags and failure modes: `docs/04-deploy.md`. Every row also exists as a make target (`make help`), so you can run `make dry-run STRATEGY=strategies/<name>.json`, `make fork`, `make rehearse`, `make diff`, `make verify` instead of remembering flags. Prefer the plain commands when you need a non-default flag.

## 7. How to talk to the human

- Start a session by saying what you will and will not do without them (section 5), and where the disclaimer is.
- Before a live broadcast, show: the chain, the vault name and symbol, the underlying, every role holder, the fee tier, whitelist and transferability settings, the gas estimate from the rehearsal, and the exact command you will run. Then ask for the yes.
- **Presenting the signing page.** When the human chooses the page: (1) start the run in the background with `make sign` or `python -m deploy <spec> --broadcast --signer browser` (plus `--i-understand-this-is-live` on a live chain); the page is up once the log prints `[browser-signer] open http://127.0.0.1:8789/`. (2) Give them the URL and say what they will see: a disclaimer to accept, a *Connect wallet* step, then one card per transaction with a Sign button (and a Skip button on optional role grants), a map of the vaults at the top and a step list on the right marking "You are here", and a status bar while the next transaction is prepared. (3) Say they have 60 minutes to connect, and that rejecting a transaction stops the run at that step (re-run the same command to resume). (4) Watch the log and report progress and the verification result. Never accept the disclaimer, connect, or sign for them. On a fork, remind them to point the wallet's network at the fork URL the page shows, and switch it back afterwards.
- When the chain, the spec and the human's memory disagree, show all three and ask.
- Echo an answer back before persisting anything that is hard to undo.
- Give the reason for a recommendation in one or two sentences ("a whitelist can be removed later but never re-added, so launching closed loses nothing").

## 8. Things that have gone wrong before

Each of these produced a check that now exists. Know why.

- A vault priced off the shared chain middleware in the logs, but its **own oracle** was unconfigured. Only `getAssetPrice(asset)` on the vault's own price manager counts; step `05_price_feeds` refuses to finish a broadcast while any asset is unpriceable.
- Lending markets shipped **without dependency-graph edges** to the idle balance market, so the vault's accounting did not cascade. Edges are now derived from `balance_fuses`; you cannot omit them.
- A supply cap was computed in underlying decimals instead of **share decimals** and shipped 100× too small. Use `total_supply_cap_underlying`; the pipeline converts with the vault's own `decimals()`.
- A dry-run once persisted a preview clone address, so a later broadcast **skipped the real clone**. Dry-runs no longer write state; still, clear state before the first live run.
- A wallet cancel on the clone left the clone's **preview** addresses in the state file; the re-run skipped the clone and sent role grants to an access manager that did not exist. Three checks now: the clone step saves addresses only after the clone is mined (and discards unsent previews), a resumed run refuses a state whose clone transaction is not mined on the connected chain or whose vault has no code (this also catches fork state reused against another fork or live, which share the chain id), and every send is refused when its target has no code (`deploy/chain_guards.py`).
- A fork run was signed in a wallet still pointed at the **live RPC**: fork and live share the chain id, so the page accepted it and a transaction landed on mainnet. The page now checks a marker account that exists only on the fork, through the wallet, on connect and before every signature.
- A spec with `deployer_temporary_owner: false` and an appointed owner other than the signer was **cloned on a fork**, then every role grant failed: the signer did not own the vault. The clone step now refuses before sending when the clone owner is not the signer.
- A universal swapper fuse was granted substrates in a **layout the fuse ignores**; every config check was green and the venue was dead. The loader enforces fuse family → encoding.
- A public RPC stalled a live broadcast mid-sequence and hand-sent follow-ups raced nonces. Use a private RPC, run detached, and resume without `--force-restart`.
- Every read-back check can be green on a vault that cannot be used: a substrate the fuse cannot act on, a market valued twice, a withdrawal path that cannot pay. The rehearsal stage (`--rehearse`) now deposits, executes every declared fuse, checks NAV after each batch and withdraws, on the fork, before anything is called verified.
- A flash-loan vault passed every configuration check and reverted `HandlerNotFound()` on its first loop: nothing had registered the **callback handler** that routes Morpho's `onMorphoFlashLoan` back into the vault. The loader now refuses a `MorphoFlashLoanFuse` without its `callback_handlers[]` entry, step `03b` writes it, and verification rebuilds the live handler map from `CallbackHandlerUpdated`.
- A second callback handler registered mid-deploy still passed: the row read only the keys the strategy named and reported "all 1 callback handlers registered". The map is the event log, so a later update overwrites, a zero handler removes, and an extra, missing, or mismatched entry fails by name.

## 9. When you are unsure

Stop and ask. A blocked deployment costs an hour. A mis-deployed vault can cost the human their capital and their reputation.

## 10. Map of the repository and related sources

This section replaces a separate `llms.txt`: this file is the entry point.

**Manual (`docs/`)**

| File | Contents |
|---|---|
| `README.md` | What the toolkit does, the three modes, the quick start, what has been verified |
| `docs/01-concepts.md` | Vaults, fuses, substrates, roles, one-way switches, lifecycle, trust order |
| `docs/02-setup.md` | Prerequisites, `.env`, anvil fork, checking the installation |
| `docs/03-strategy-json.md` | Field reference for `strategies/<name>.json` and the chain contexts |
| `docs/04-deploy.md` | Dry-run, fork rehearsal, live broadcast, vault sets, verification, recovery |
| `docs/05-human-in-the-loop.md` | What only the human decides and how to ask |
| `docs/06-troubleshooting.md` | Symptoms, causes, fixes |
| `docs/07-resources.md` | Public sources and common on-chain reads |
| `docs/08-glossary.md` | Terms |
| `docs/09-using-with-your-agent.md` | How each agent tool finds this file, a starter prompt |
| `docs/10-hardening.md` | Role handover, delays, the deployer's renounce, front-end listing |
| `docs/11-crosschain-lanes.md` | Cross-chain lane (CCIP, Arbitrum ↔ HyperEVM): contracts, setup order, gas rules; manual for now |
| `DISCLAIMER.md`, `CONTRIBUTING.md`, `SECURITY.md` | Terms of use; adding chains, fuses and steps; reporting a vulnerability |

**Reference files**

| Path | Contents |
|---|---|
| `strategies/example-usdc-aave-base.json` + `.md` | Placeholder single-venue USDC vault on Base; every address is an anvil test account, so the pipeline refuses it on a live chain |
| `strategies/example-wsteth-usdc-loop-base.json` + `.md` | Placeholder leveraged wstETH/USDC loop on Morpho Blue (Base): collateral, borrow and flash-loan fuses, the callback handler, the legacy swapper, scheduled withdrawals, and what the alpha does after deployment |
| `rehearsals/` | The SDK fuse actions the fork rehearsal runs for each example |
| `templates/strategy-spec.md` | The shape of a human spec, with provenance tags |
| `schema/strategy.schema.json` | Validation schema for strategy files |
| `contexts/ipor-abi/` | Vendored ipor-abi snapshots: every IPOR contract address the pipeline uses (`make ipor-abi` refreshes them) |
| `contexts/<chain>.json` | Optional per-chain overrides: public RPC, pins with reasons, aliases, external addresses, tokens; `make check-context CONTEXT=<chain>` checks a chain |

**Outside this repository:** `docs/07-resources.md` lists the public sources (docs.ipor.io, ipor-abi, the SDK, its deploy skill and worked examples, the MCP server, the alpha example bot) and the on-chain reads you will do often.
