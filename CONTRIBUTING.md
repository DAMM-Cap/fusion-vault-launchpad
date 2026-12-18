# Contributing

Thank you. This repository moves real funds, so contributions are held to the same standard as the pipeline itself: deterministic, tested, traceable to a public source.

## Ground rules

- **English** for code, comments, docs, commit messages and specs.
- **Every on-chain fact needs a public source.** Fuse addresses, selectors, substrate layouts and role ids must be traceable to [`IPOR-Labs/ipor-abi`](https://github.com/IPOR-Labs/ipor-abi), [`IPOR-Labs/ipor-fusion`](https://github.com/IPOR-Labs/ipor-fusion) on `main`, or a live read. Record the date in the commit.
- **Pure core, thin I/O.** Decidable logic (encoders, graph derivation, guards, plan diff) lives in SDK-free modules under `deploy/` and is unit-tested. Chain I/O lives at the edges (`sdk_session.py`, the step modules, `verification.py`).
- **Never weaken a guard to make a run pass.** If a check blocks you, the config is wrong or the check is wrong; fix the right one and add a test.
- **Incidents become checks.** When a deploy goes wrong, the fix is a verification row, a loader rule or a guard, plus a line in `AGENTS.md` §8 and `docs/06-troubleshooting.md`.
- **No private dependencies.** Nothing in this repository may require access to IPOR Labs internal systems, private repositories, internal MCP servers or private boards. If a public equivalent does not exist, the feature does not belong here.

## Development setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest              # SDK-free; run locally before a PR (CI uses Python 3.13)
python tools/sdk_smoke.py     # runs steps through the pinned SDK on an in-memory node; run it after any SDK pin change
```

The daily `main` run, and a manual dispatch of the same workflow on `main`, runs `pytest`, then validates every file under `strategies/` and `contexts/` against the schemas. A second job (`import-smoke`) installs the runtime dependencies, imports every module, answers `--help`, lints the example specs and runs `tools/sdk_smoke.py`, which catches an SDK release that changes the wrapper API the steps call (imports alone do not). Pull requests do not trigger that workflow; run the same commands locally and record them in the PR body.

## Common contributions

### Adding a chain

1. Create `contexts/<ctx>.json` with only `public_rpc` (a read-only public endpoint), where `mainnet-<ctx>` is the folder name in `ipor-abi/mainnet/`. Do not write IPOR contract addresses: they come from ipor-abi. Add `pins`, `aliases`, `tokens` or `markets` only when a strategy needs them (`docs/03-strategy-json.md` §4).
2. Run `make ipor-abi` to vendor the snapshot and add the chain id to `CHAIN_IDS` in `deploy/context.py`, then `make check-context CONTEXT=<ctx>` until it reports no failure.
3. Run a dry-run and a fork rehearsal for at least one strategy on the chain before opening the PR, and attach the verification report.

### Adding a fuse to a context

Usually unnecessary: a strategy can name a fuse by its `FuseWhitelist` type name and the address is resolved on-chain (`deploy/fuse_resolver.py`). Name a fuse by its whitelist type or its ipor-abi key; add an `aliases` entry only when a strategy must use a third name, and a `pins` entry (address, reason, date) only to choose one of several active versions or for a fuse ipor-abi does not list. When you do:

1. Confirm it is whitelisted: `getFusesByMarketId(marketId)` on the chain's `FuseWhitelist`.
2. Confirm `MARKET_ID()` on the fuse.
3. Name it consistently with the `ipor-abi` README.
4. If it is a new **family** with its own substrate layout, add an encoder (and a decoder for canonical checks) in `deploy/encoders/substrates.py`, register it, extend the schema enum, and add golden tests in `tests/test_encoders.py`. Add the name → encoding rule in `deploy/swapper.py` if it is a swapper.
5. If it can sit on the instant queue, add its minimum params to `QUEUE_MIN_PARAMS` in `deploy/fuses.py`.

### Adding a deploy step

Steps are modules in `deploy/steps/` exposing `NAME` and `run(cfg, deploy_ctx, session, instance, state, broadcast)`. Register the module in `_STEP_MODULES` in `deploy/steps/__init__.py` (order matters; document the new index in `docs/04-deploy.md`). A step must:

- skip itself when `state.has_step(NAME)`;
- record every intended action through `session.recorder.add(...)` **before** sending, and fill `executed` / `tx_hash` / `gas_used` after;
- call `state.record(NAME, tx_hashes, notes)` only on broadcast;
- never persist a dry-run result that a later broadcast could mistake for real state.

Add a verification row in `deploy/verification.py` for whatever the step configures.

### Adding a rehearsal script

A strategy that declares functional fuses needs `rehearsals/<name>.py` exposing `build_batches(env, stage) -> list[RehearsalBatch]` (`deploy/rehearsal_rules.py`). Build the actions with the SDK fuse wrappers, copying the closest walk in the SDK's `tests/test_simulate_*.py`; declare every fuse a batch exercises. `stage == "open"` runs after the deposit, `"unwind"` before the withdrawal. Keep the numbers derived from `env` reads (balances, positions), never hard-coded, so the script survives a different fork block.

## Pull requests

- One concern per PR.
- **Verify the PR locally.** CI does not run on push or pull request. Before opening, run `python -m pytest`, and `python tools/sdk_smoke.py` when the SDK pin or a step wrapper changes. A fork rehearsal log (or `--verify-only` output) is still required for every step or encoder change.
- **Record the local commands and their results in the PR body.** Merging does not wait on CI.
- **A Dependabot or `ipor-fusion` pin-bump PR has no CI.** The reviewer runs `python -m pytest` and `python tools/sdk_smoke.py` locally before merging.
- Tests for every pure change.
- Update the docs page that describes what you touched.
- Do not commit anything under `.deploy-state/`, `.env`, or a real client's strategy files without their consent.

CI on this fork runs on `main` once a day at 06:15 UTC, and when someone dispatches the `ci` workflow on `main` by hand (`gh workflow run ci.yml --ref main`; a dispatch on any other ref is skipped). The scheduled run checks out `main`. A `changes` job first skips the run when no file outside `docs/` and top-level `*.md` changed since the last run whose `changes` job succeeded; if that last run was red, it fails instead, so a red daily run stays red until code changes or someone dispatches with `-f force=true`. A red daily run gets its own fix PR. GitHub disables scheduled workflows in a public repository after 60 days with no activity; re-enable `ci` from the Actions tab (open the workflow, then Enable workflow). This schedule and `.github/scripts/nightly-changes.sh` are a DAMM-only divergence from upstream: do not offer them upstream, and keep that commit on top when rebasing onto IPOR-Labs.

## Reporting a problem

Open an issue with: the command, the strategy JSON (redact addresses if needed), the chain and RPC type (public, private, fork), the full output, and the `.plan.json` / `.run.json` if a deploy was involved. For anything that looks like a security issue in the Fusion contracts themselves, use the disclosure channels listed at [docs.ipor.io](https://docs.ipor.io) rather than a public issue.

A script may also define `prepare(env) -> list[str]` for fork-only third-party state (see `docs/04-deploy.md` §4a); every line it returns is reported as a fork assumption. Keep it idempotent: a re-run against the same fork must not double-seed.
