# pebble-tech/hermes-agent

Fork of [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) used as the deploy target for [pebble-tech/nudge-hermes-agents](https://github.com/pebble-tech/nudge-hermes-agents) customer VPSes. `main` is a runtime-ready integration branch — clone it and it works.

> **As of 2026-12-30:** open upstream PRs: [#16489](https://github.com/NousResearch/hermes-agent/pull/16489) (busy-path `pre_gateway_dispatch`), [#61538](https://github.com/NousResearch/hermes-agent/pull/61538) (Telegram forum topic quote-reply), [#137187](https://github.com/NousResearch/hermes-agent/pull/137187) (cancelled turn interrupts the agent), [#165288](https://github.com/NousResearch/hermes-agent/pull/165288) (`transform_inbound_media` plugin hook, carried since 2026-12-07) and [#179626](https://github.com/NousResearch/hermes-agent/pull/179626) (Moonshot/Kimi: free-form tool objects keep numbers and arrays, carried since 2026-12-30). [#20713](https://github.com/NousResearch/hermes-agent/pull/20713), [#53544](https://github.com/NousResearch/hermes-agent/pull/53544), [#89399](https://github.com/NousResearch/hermes-agent/pull/89399), [#96053](https://github.com/NousResearch/hermes-agent/pull/96053) and [#126103](https://github.com/NousResearch/hermes-agent/pull/126103) were closed upstream on 2026-10-12; their branches are still carried as fork-only patches, as is `feat/web-search-depth`. `carry/feat/web-search-depth` leaves `tests/fixtures/prompt_surface/surfaces.json` as upstream has it, because that generated file conflicted on most syncs; `tests/ci/test_prompt_surface.py` therefore fails on fork `main` by design (the carry test gate does not run `tests/ci`). Do not regenerate it on the carry. [#24853](https://github.com/NousResearch/hermes-agent/pull/24853) (diagnostic status) and `fix/gateway-log-no-message-text` were dropped on 2026-11-24 because upstream covers both. Three carries were added on 2026-12-16: `feature/batched-raw-messages` (#110) and `feature/cron-notice-before-transform` (#109), both fork-only, and `feature/opencode-go-tool-images` (#111), to be dropped when upstream merges its equivalent, [#158623](https://github.com/NousResearch/hermes-agent/pull/158623). `fix/systemd-stop-timeout-scope` (KAI-405, fork-only) was added on 2026-12-22, to be dropped when upstream merges one of its equivalents: [#103086](https://github.com/NousResearch/hermes-agent/pull/103086), [#108072](https://github.com/NousResearch/hermes-agent/pull/108072), [#161031](https://github.com/NousResearch/hermes-agent/pull/161031) or [#168727](https://github.com/NousResearch/hermes-agent/pull/168727). `fix/whatsapp-no-silent-inbound-loss` (KAI-366, fork-only) and `feature/session-partition` (KAI-342, fork-only) were added on 2026-12-23. Otherwise `main = upstream/main + ops-overlay + cherry-picked carry/* branches`.

## Branches

| Branch | Contents | Rebased daily | Use |
|---|---|---|---|
| `main` | Rebuilt each sync run as: upstream `main` + `ops-overlay` + every open `FEATURE_BRANCHES` entry. | yes (rebuilt) | **Deploy from here.** `git clone && git checkout main`. |
| `ops-overlay` | Upstream `main` + one commit containing `.github/workflows/sync-upstream.yml` and this `FORK.md`. | yes | Source of truth for fork-level ops. |
| `carry/<name>` | One fork patch each; `FEATURE_BRANCHES` lists only these. | in the runner only | What the sync builds `main` from. Moved only by a conflict fix. |
| `<name>` / `pr/<name>` | Head of an open upstream PR. | no | Human-only. Never in `FEATURE_BRANCHES`. |

Other branches and tags are inherited from the initial fork and are **not** maintained — they will drift over time. Only `ops-overlay` and `main` are pushed by the sync workflow.

### Carry and PR branches

A patch the fork carries and a patch offered upstream are separate branches, so fork upkeep never moves an upstream PR (each push re-runs Nous CI and resets maintainer approval) and fork-only changes never leak into one.

- **`carry/<name>`** is what `main` is built from. The sync rebases it in the runner and never pushes it. On a conflict, the recovery agent or a human rebases it, runs the carry tests (focused tests, the carry's own test files, and the carry test gate on a cloud agent or CI runner only, never on a personal machine) and only then force-pushes it.
- **PR branches** (the open PRs' existing heads, such as `fix/busy-path-pre-gateway-dispatch-upstream`, and every `pr/<name>`) are human-only. A ruleset lets only repository and org admins push them. It blocks the Cursor recovery App (`cursor[bot]`), but not the sync: `SYNC_PUSH_TOKEN` is Kong's admin PAT, which bypasses the ruleset, so the sync stays off PR branches only because its code pushes just `ops-overlay` and `main`. A Kong token in the Cursor agent's `GH_TOKEN` would bypass it too. Follow-up: a non-admin machine-user PAT for `SYNC_PUSH_TOKEN`. Refresh one only on purpose (a maintainer asks, or an upstream fix needs it) by cherry-picking the non-`[fork-only]` commits from `carry/<name>` in one push.
- **Fork-only tweaks** go on `ops-overlay`, or as commits titled `[fork-only] ...` at the tip of `carry/<name>`. Never on a PR branch.
- **New upstream PRs** come from `pr/<name>`, cut from `carry/<name>` with the `[fork-only]` commits dropped.
- **After upstream merges a PR**, drop `carry/<name>` from `FEATURE_BRANCHES` and delete both `carry/<name>` and the PR branch.
- **Automation pushes only `carry/*` and `ops-overlay`.** On a test failure or a semantic conflict (upstream refactored the area or merged an equivalent fix) it pushes nothing and alerts Kong with the conflict diff and the test output. An equivalent upstream fix is a semantic conflict, so retiring a carry (dropping it from `FEATURE_BRANCHES`, deleting its branches) is Kong's call, never the agent's. It never takes upstream's side of a carry hunk without checking that hunk's callers.
- **Before merging a change to `sync-upstream.yml` or the carry test gate**, cancel any queued sync run (`gh run list -R pebble-tech/hermes-agent -w sync-upstream.yml -s queued`, then `gh run cancel <id>`). A queued run keeps the workflow file it was triggered with, so it would run the old definition after the merge.

## How the fork stays current

A scheduled GitHub Actions workflow ([`.github/workflows/sync-upstream.yml`](.github/workflows/sync-upstream.yml)) runs daily at 03:00 UTC and on manual dispatch. Each run:

1. Fetches `NousResearch/hermes-agent:main`.
2. Rebases `ops-overlay` onto `upstream/main`.
3. Rebases each `carry/*` branch in `FEATURE_BRANCHES` onto `upstream/main` inside the runner only. These rebases feed step 4 and are never pushed. A carry moves only when someone resolves a conflict on it and pushes it (see recovery below).
4. Rebuilds `main` from scratch: checks out `upstream/main`, then cherry-picks `ops-overlay` followed by each feature branch's commits.
5. Strips upstream GitHub Actions workflows from integration `main`, keeping only the `WORKFLOW_ALLOWLIST` (default: `sync-upstream.yml`, `test-cursor-webhook.yml`, `sealed-release.yml`). This fork is a deploy target — Nous CI/publish/autofix should not re-run here; the carry test gate in this workflow (step 8) is the check. The strip must happen before the push: the push uses a PAT, and PAT pushes trigger workflows, so any upstream push-on-main workflow still on `main` would run once.
6. Installs `hermes-agent` from the rebuilt `main` via `uv`.
7. Runs focused tests:
   - `tests/gateway/test_pre_gateway_dispatch.py` (regression for the hook contract our gateway-policy plugin depends on)
   - `tests/gateway/test_session.py` (regression for WhatsApp canonical session keying)
   - `tests/gateway/test_telegram_send_reply_markup.py` (regression for plugin send markup via #96053)
   - `tests/hermes_cli/test_plugins.py`
8. Runs the carry test gate ([`.github/scripts/carry_test_gate.py`](.github/scripts/carry_test_gate.py), taken from the rebased `ops-overlay`) on the rebuilt `main` against a checkout of the same `upstream/main`. Its candidate run is split across `SHARD_COUNT` parallel jobs, all on the same commit. See [The carry test gate](#the-carry-test-gate).
9. Clones `pebble-tech/hermes-plugin-gateway-policy` and runs its test suite (smoke-test catches plugin-side drift).
10. On success → uploads the gate report as artifact `carry-test-gate-<main sha>`, pushes `ops-overlay` and `main` in one atomic push, each leased on the sha origin had before this run rebased it (if either moved, neither is pushed), then records a `carry-test-gate` success commit status on the pushed `main` that points to the run. The push requires the gate's success. `carry/*` and PR branches are not pushed.
11. Disables, through the Actions API, every active workflow in the repo whose file name is not in `WORKFLOW_ALLOWLIST` (default: `sync-upstream.yml`, `test-cursor-webhook.yml`, `sealed-release.yml`). This covers `ops-overlay`, the carried branches and fork PRs, which keep upstream's files. It runs after the push, and also when the sync failed part-way (from the `report` job, which runs only then), so a new upstream workflow is disabled on the next run either way. A cancelled run runs no cleanup, unlike the old single job's `always()` step; the next sync does it, and it is idempotent. The list is the one the rebased `ops-overlay` reloads, passed from the `build` job; if that output is ever missing (a failure before the reload, or a dropped job output), cleanup uses this workflow file's own list, which differs only when the overlay changed the allowlist in that run. It never fails the sync: a workflow it cannot disable is logged as a `::warning::`. Workflows already disabled by hand are left alone. This fork is a deploy target — Nous CI/publish/autofix should not run here; the carry test gate in this workflow is the check.
12. On **any** failure → opens (or comments on) a `sync-failure`-labelled issue with the run URL, upstream SHA, failed step/branch, and a machine-readable `sync-failure` YAML block. Optionally POSTs the same payload to a Cursor automation webhook (see [FORK_SYNC_AUTOMATION.md](FORK_SYNC_AUTOMATION.md)). Never force-pushes a broken state.

### The carry test gate

A carry that rebases or cherry-picks cleanly can still break Hermes: on 12-15 Nov 2026, rebases that applied as text left `run_adapters.py` importing a name its carry had moved (the reconnect watcher died after any platform drop) and dropped an import a new upstream line used. The gate looks for what the carries broke, not for everything that fails:

1. Every `test_*.py` under upstream's `tests/gateway` and `tests/agent`, plus every test file the rebuilt `main` adds or changes against `upstream/main`, runs in its own pytest process on the rebuilt tree. A test file under those directories on `upstream/main` that the rebuilt tree lacks fails the sync, so a rebase cannot drop an upstream test file unseen; a carry that deletes or renames one on purpose lists it in the script's `DELETED_TEST_ALLOWLIST` with a reason.
2. Each file with a failure runs again on plain `upstream/main` at the same base, with the same environment. A failure that also happens there is upstream's.
3. Each remaining failure runs again on its own. One that passes alone is order-dependent noise (batched Telegram tests fail that way even on upstream): it is listed in the run summary and does not fail the sync.
4. `ruff check --select F821,F823` runs on both trees. A finding the rebuilt tree has and upstream does not (compared by file, code and message, so a moved line is not new) fails the sync.
5. Every `from <local module> import <name>` in both trees, lazy imports inside functions included, is resolved statically against the tree's own files. An import the rebuilt tree cannot resolve and upstream can (compared by file, module and name) fails the sync. This is the reconnect watcher's class: a lazy import no test reaches. A name bound only at runtime goes in the script's `IMPORT_ALLOWLIST` with a reason.

The workflow splits step 1 across jobs, because one runner took 73-121 minutes for it. The `build` job rebuilds `main` and hands it to the other jobs as a git bundle, so they test the same commit the push publishes. Each `shard` job runs one slice of the files (`--shard I/N`): the script computes the same partition on every runner from the candidate tree, longest files first, weighted by upstream's `scripts/run_tests_slice_weights.json` and by file size for files it does not list. A shard writes each file's failing tests and seconds, and fails only if it cannot run or write that result. The `gate` job then runs the script with `--merge`, which does steps 2-5 and gives the verdict on the shards' results. It refuses (exit 2) unless there are exactly `SHARD_COUNT` results, each for this candidate, base, scope and gate script, with no file twice, that together cover exactly the scope it computes itself: a lost or partial shard fails the gate and never shrinks it. Run without `--shard` or `--merge`, the script does all of it in one process, as below.

`SHARD_COUNT` is 6. Measured in Dec 2026 from the first shard's start to the end of the gate step: 4 shards took 37-43 minutes, 6 shards 25-27 minutes, against a 35-minute target. The shards are uneven because the weights file does not match real times (the slowest shard took about 40% longer than the fastest), so refresh `scripts/run_tests_slice_weights.json` before adding more shards. The partition runs the longest files first, while the old single run went in alphabetical order. A test that depends on what earlier files left behind can therefore change result: in Dec 2026 one gateway test failed only when no earlier test had warmed the `.pyc` cache. It failed on the upstream re-run too, so it counted as upstream's and the verdict did not change.

A failure stops the run before anything is pushed, and the sync-failure issue names `failed_step: carry-test-gate` (also for a shard that could not run, a refused merge or a failing gate unit test; the run log says which; those usually point at the runner, the workflow or the gate, and at a carry only when the gate cannot read the candidate tree, such as a malformed `scripts/run_tests_slice_weights.json`). Branches pushed by hand or by the Cursor recovery automation reach `main` only through this gate. The gate's verdict is recorded as a `carry-test-gate` commit status on the pushed `main`, and [sealed releases](#sealed-releases) refuse a commit without it. The gate cannot be skipped: a `skip_tests` dispatch skips only the focused tests (step 7) and the plugin smoke test (step 9).

The four focused tests (step 7) still run; they fail on any failure, upstream's included, because they cover contracts our plugins depend on: the `pre_gateway_dispatch` hook firing, WhatsApp session keying, plugin manifests loading. Upstream workflows stay in the tree on `ops-overlay` (so rebases stay clean) and are removed from rebuilt `main` (step 5); the sync also disables them in the Actions settings (step 11) on every other branch, so they do not schedule or open autofix PRs on this fork. Enabling one by hand is undone on the next sync unless it is in `WORKFLOW_ALLOWLIST`.

Run the gate only on a cloud agent or CI runner (the Cursor automation's VM is one). Never run it on someone's own laptop or desktop: it runs every gateway and agent test file twice, one pytest process each, and took 3.5 hours at full CPU on a Mac on 2026-12-01. There, run only the focused tests and the carry's own test files, then push: the sync runs the gate before anything reaches `main`, so a carry that breaks it is caught there.

To run the gate on a rebuilt `main` (cloud agent or CI runner), in one process:

```bash
git worktree add --detach ../upstream-base upstream/main      # the same base the build used
python .github/scripts/carry_test_gate.py --candidate . --base ../upstream-base
```

To try a change to the sync or the gate, push it on a branch cut from `ops-overlay` and dispatch the workflow on that branch (`gh workflow run sync-upstream.yml --ref <branch>`). On any ref other than `main` and `ops-overlay` the workflow runs in test mode: it builds `main` with that branch as the overlay, runs the build, shards and gate, and uploads the evidence artifact, but pushes nothing, posts no status, disables no workflow, files no issue and calls no webhook. When a job fails there, the `report` job still runs and prints what it would act on (the allowlist, upstream sha, failure record and the workflows it would disable), with no write. A test-mode dispatch can also pin the upstream commit with `-f upstream_sha=<sha>` (40 hex, upstream `main` or an ancestor of it), so runs repeat on one base, for example the base of the last green sync while today's upstream conflicts with a carry. Pin a commit no older than the overlay's and the carries' upstream base, or their rebase replays newer upstream commits as if they were fork changes. A sync on `main` or `ops-overlay` refuses the input. Its tests for the gate's partition, merge and push lease are in `.github/scripts/test_carry_test_gate.py` (`python .github/scripts/test_carry_test_gate.py`, stdlib only); the build job runs them on every sync.

## Adding a new fork patch

1. Branch off `upstream/main`, make the commit.
2. Push it to this fork as `carry/<name>`.
3. Add `carry/<name>` to the `FEATURE_BRANCHES` env var in the sync workflow. Commit via `ops-overlay`.
4. Next scheduled run (or manual dispatch) folds it into `main`.
5. To offer it upstream, push `pr/<name>` (from `carry/<name>`, without `[fork-only]` commits) and open the PR from it. See [Carry and PR branches](#carry-and-pr-branches).

When an upstream PR merges, drop `carry/<name>` from `FEATURE_BRANCHES` via an `ops-overlay` commit and delete both `carry/<name>` and the PR branch from the fork. The cherry-pick becomes a no-op once upstream absorbs the change.

Carried branches keep their last pushed base, because the sync no longer pushes them, so each run's rebase depends on that older history. If upstream absorbs only part of a patch, a clean daily rebase can turn into a conflict; the normal recovery path handles it. If upstream absorbs a change and later reverts it, a stale branch can bring it back into integration `main`. Only commits whose patch-id exactly matches an upstream commit are dropped. So drop a carry from `FEATURE_BRANCHES` as soon as upstream absorbs it. Refreshing an upstream PR is a separate, human step (see [Carry and PR branches](#carry-and-pr-branches)).

## Recovering from a sync failure

When sync fails, the workflow files a `sync-failure` issue with structured metadata. Recovery options:

1. **Cursor automation** (recommended once configured) — webhook triggers a cloud agent that follows [`.cursor/skills/recover-fork-sync/SKILL.md`](.cursor/skills/recover-fork-sync/SKILL.md). One-time setup: [FORK_SYNC_AUTOMATION.md](FORK_SYNC_AUTOMATION.md).
2. **Manual** — fix the failing **source branch** (`ops-overlay` or a `carry/*` entry of `FEATURE_BRANCHES`), not integration `main` and not a PR branch:

```bash
git fetch upstream
# Identify failed_branch from the issue sync-failure block, then:
git checkout <branch>              # ops-overlay or carry/*
git rebase upstream/main           # resolve conflicts, or drop branch if upstream absorbed it
uv python install 3.14
uv sync --locked --python 3.14 --extra all --group dev
source .venv/bin/activate
python -m pytest tests/gateway/test_pre_gateway_dispatch.py \
                 tests/gateway/test_session.py \
                 tests/gateway/test_telegram_send_reply_markup.py \
                 tests/hermes_cli/test_plugins.py -q
# For a carry on a cloud agent, also run the carry test gate on a rebuild of
# main (see "The carry test gate"; never on a personal machine); a fix that makes it pass by taking upstream's
# side of a conflict is how the 12-15 Nov breaks shipped. If a test fails or
# upstream refactored the area or merged an equivalent fix, do not push.
git push --force-with-lease origin <branch>   # carry/* or ops-overlay only
gh workflow run sync-upstream.yml --repo pebble-tech/hermes-agent --ref main
```

Close the open `sync-failure` issue after the next sync succeeds.

## Sealed releases

[`.github/workflows/sealed-release.yml`](.github/workflows/sealed-release.yml) builds a read-only release for one pinned commit (manual dispatch with `sha` and `tag_prefix`). It runs upstream's native payload recipe (`scripts/bundles/native.py`) from a checkout of that commit through [`.github/scripts/sealed_release_build.py`](.github/scripts/sealed_release_build.py), with four deviations: extras `all,messaging,exa` (`exa` is the web search backend our profiles use and is not in `all`), no shipped uv cache, `scripts/whatsapp-bridge` kept with prebuilt `node_modules`, and the optional `llamacpp-*` and `cua-driver` tools left out of the tool store.

- The tree is built at its install path `/opt/hermes/releases/<sha>`; it is not relocatable.
- Two targets, each built on a GitHub runner of its own architecture, because native.py builds for the machine it runs on: `linux-x64` on `ubuntu-24.04` and `linux-arm64` on `ubuntu-24.04-arm`. The build script's `--target` must match the runner's PM target, and `release.json` `target` records it.
- The release is tagged `<prefix>/<YYYYMMDD>-<sha12>` on the pinned commit, which also keeps that commit from garbage collection. Assets: `hermes-sealed-<sha>-linux-x64.tar.gz` and `hermes-sealed-<sha>-linux-arm64.tar.gz` (each with top directory `<sha>/`; per-target tools such as node and python sit in `tools/<name>-<version>-<target>/`), and one `checksums.txt` covering both.
- Jobs: `resolve` (tag) → `build` (per target) → `verify` (per target) → `publish`. Each `verify` job takes its target's built asset on a clean runner of that architecture, checks the layout, then runs `bin/hermes --version`, the key imports and the bundled tools as a non-root user with the tree read-only, lazy installs disabled and no network.
- Both or nothing: `publish` runs only when every `build` and `verify` job passed. If one fails, nothing is published and the tag is left without a release, so the next dispatch reuses it. After creating the release, `publish` downloads it back and withdraws it (tag kept) unless it serves exactly the verified files and checksums.

The `resolve` job also refuses a commit unless the gate passed for it. The status alone is not proof, since any workflow run with `statuses: write` can post one with any link, so `resolve` follows it to the run and requires all of:

- the newest `carry-test-gate` status on the commit is `success`, by `github-actions[bot]`, and links to a run of this repo;
- that run is `sync-upstream.yml` on `main` or `ops-overlay`, from a schedule or manual dispatch, completed with conclusion `success`;
- its `Carry test gate (fork-only failures)` step concluded `success`;
- it holds an artifact named `carry-test-gate-<sha>` for this exact commit. The sync uploads it only after its gate passed, named for the `main` it tested, and an artifact belongs to the run that uploaded it.

So release a fork `main` commit pushed by such a run, while the run's artifacts are retained (90 days by default). This applies to both prefixes.

Use the `deploy-test` prefix for trial runs; it is allowed from any branch. The `deploy` prefix is refused unless the run is a manual dispatch on `main`, so a production release is always built by reviewed code.

### Tagging a release

The workflow's `GITHUB_TOKEN` has no `workflows` permission, so GitHub refuses it a new tag on a commit whose `.github/workflows` differ from `main`. That is true of almost every older pin, so **the operator pushes the tag before dispatching**:

```bash
sha=<sha40>
tag="deploy/$(date -u +%Y%m%d)-${sha:0:12}"
git push origin "${sha}:refs/tags/${tag}"
gh workflow run sealed-release.yml --ref main -f sha="$sha" -f tag_prefix=deploy
```

The resolve step then:

- uses an existing `<prefix>/<YYYYMMDD>-<sha12>` tag if it points exactly at the commit (annotated tags are peeled) and has no release yet;
- refuses if that tag points elsewhere, if a release already exists on it, or if more than one tag matches the commit;
- otherwise tries to create the tag itself, and on a 403 fails with the `git push` command to run.

Publishing only creates the release on the existing tag (`gh release create --verify-tag`); it never creates a ref. Just before creating the release it checks the tag again: if the tag moved off the commit or gained a release during the build, nothing is published. If the tag moves in the seconds between that check and the create, the run deletes its own release by id and fails; the tag stays for the operator. It recognises its release by the run-attempt line in the notes, and if it cannot, it deletes nothing and asks for a check by hand.

## Consuming this fork

### As a runtime / deploy target

```bash
git clone https://github.com/pebble-tech/hermes-agent.git
cd hermes-agent   # main (default branch) = integration build
```

Or install directly via pip:

```bash
pip install "git+https://github.com/pebble-tech/hermes-agent.git@main#egg=hermes-agent[all]"
```

### As a Hermes Agent contributor

Use `NousResearch/hermes-agent` directly. This fork is purely a stable deploy target for our VPSes; it carries no patches that aren't either already upstream or on their way upstream.

**AI agents working in this fork:** follow [.cursor/rules/fork-contributor-workflow.mdc](.cursor/rules/fork-contributor-workflow.mdc) — upstream PR branch bases, fork-only vs upstream PR targets, and core vs plugin decisions.

## Upstream PR history

| PR | Branch | Status |
|---|---|---|
| [NousResearch/hermes-agent#13445](https://github.com/NousResearch/hermes-agent/pull/13445) | `feature/pre-gateway-dispatch` (deleted) | Merged via [#15050](https://github.com/NousResearch/hermes-agent/pull/15050) on 2026-04-24 |
| [NousResearch/hermes-agent#14904](https://github.com/NousResearch/hermes-agent/pull/14904) | `feature/whatsapp-dm-canonical-session-key` (deleted) | Merged via [#15191](https://github.com/NousResearch/hermes-agent/pull/15191) on 2026-04-24, plus an upstream follow-up that extracted the JID/LID helpers into `gateway/whatsapp_identity.py`. |
| [NousResearch/hermes-agent#16445](https://github.com/NousResearch/hermes-agent/pull/16445) | `feat/whatsapp-forward-owner-messages-upstream` | **Closed** 2026-06-30; landed via [#55584](https://github.com/NousResearch/hermes-agent/pull/55584) with authorship preserved. |
| [NousResearch/hermes-agent#16485](https://github.com/NousResearch/hermes-agent/pull/16485) | `fix/whatsapp-forward-owner-allowlist-upstream` | **Closed** 2026-06-30; landed via [#55584](https://github.com/NousResearch/hermes-agent/pull/55584) with the owner-forward feature (secure-by-default). |
| [NousResearch/hermes-agent#16489](https://github.com/NousResearch/hermes-agent/pull/16489) | `fix/busy-path-pre-gateway-dispatch-upstream` | **Open.** Run `pre_gateway_dispatch` on the busy path so plugins can `skip` mid-run inbounds. |
| [NousResearch/hermes-agent#17165](https://github.com/NousResearch/hermes-agent/pull/17165) | `feature/whatsapp-inbound-text-batch` (deleted) | **Closed** 2026-05-30 without merge. Text debounce superseded on upstream `main` by `b0ce47daa` / `cddb7283d`. Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#18413](https://github.com/NousResearch/hermes-agent/pull/18413) | `fix/auxiliary-opencode-strip-trailing-v1` (deleted) | **Closed** 2026-07-12 without merge. Trailing `/v1` strip already on main via `build_anthropic_client` (`85e6232a0`, in `v2026.6.19`). Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#20713](https://github.com/NousResearch/hermes-agent/pull/20713) | `feature/end-turn-tool-contract-upstream` | **Closed** 2026-10-12 without merge; still carried, fork-only. Let terminal/plugin tools end a turn without triggering the empty-after-tools nudge path. |
| [NousResearch/hermes-agent#20747](https://github.com/NousResearch/hermes-agent/pull/20747) | `fix/launcher-symlink-clobber-upstream` (deleted) | **Closed** 2026-05-24 without merge. Core fix superseded on upstream `main` by `c75e1a03f` (Closes #21454). Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#24853](https://github.com/NousResearch/hermes-agent/pull/24853) | `fix/diagnostic-status-leak-and-end-turn-nudge` | **Closed** 2026-10-12 without merge. Upstream suppresses recovery statuses itself (`display.suppress_warning_notifications`). Removed from `FEATURE_BRANCHES` 2026-11-24; branch kept as a rollback. |
| [NousResearch/hermes-agent#25119](https://github.com/NousResearch/hermes-agent/pull/25119) | `fix/queued-followup-media-delivery-upstream` (deleted) | **Closed** 2026-08-09 without merge. Queued follow-up MEDIA delivery landed via [#82162](https://github.com/NousResearch/hermes-agent/pull/82162). Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#25183](https://github.com/NousResearch/hermes-agent/pull/25183) | `fix/queued-followup-history-persistence-upstream` | **Merged** on upstream `main` as commits `9a815b6c8` and `cc64a04f6`. Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#53038](https://github.com/NousResearch/hermes-agent/pull/53038) | `fix/stt-echo-toggle` (deleted) | **Closed** 2026-07-06 without merge. STT echo toggle superseded on upstream `main` as `bfc526272` / `4be749d15` (`stt.echo_transcripts`). Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#53544](https://github.com/NousResearch/hermes-agent/pull/53544) | `fix/undelivered-tool-call-content` | **Closed** 2026-10-12 without merge; still carried, fork-only. Recover material assistant content generated during tool calls when interim delivery is disabled. |
| [NousResearch/hermes-agent#61538](https://github.com/NousResearch/hermes-agent/pull/61538) | `fix/telegram-forum-topic-reply-anchor` | **Open.** Quote-reply the triggering message in Telegram forum/supergroup topics (topic routing still uses `message_thread_id`). |
| [NousResearch/hermes-agent#85081](https://github.com/NousResearch/hermes-agent/pull/85081) | `fix/whatsapp-profile-route-identity` (deleted) | **Closed** 2026-09-02 without merge. WhatsApp profile_routes JID/LID/number matching landed upstream as `dca9a54427`. Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#85204](https://github.com/NousResearch/hermes-agent/pull/85204) | `fix/multiplex-secondary-mcp-discovery` (deleted) | **Closed** without merge. Multiplex MCP discovery landed upstream as `ee0e234a2c`. Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#85205](https://github.com/NousResearch/hermes-agent/pull/85205) | `fix/multiplex-session-profile-fence` (deleted) | **Closed** without merge. Multiplex session peer-fallback fence landed upstream as `7463cd1202` (#74285, #88381). Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#85355](https://github.com/NousResearch/hermes-agent/pull/85355) | `fix/multiplex-slash-cmd-profile-stamp` (deleted) | **Closed** 2026-09-02 without merge. Superseded by [#101247](https://github.com/NousResearch/hermes-agent/pull/101247) (`0437fe66f77`). Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#89000](https://github.com/NousResearch/hermes-agent/pull/89000) | `feat/update-ref` | **Open**, not carried. `hermes update --ref` for pinning an install to a git ref. Deploys install sealed releases now, so nothing here uses it. Removed from `FEATURE_BRANCHES` 2026-09-29; branch kept. |
| [NousResearch/hermes-agent#89399](https://github.com/NousResearch/hermes-agent/pull/89399) | `feat/compression-summary-instructions` | **Closed** 2026-10-12 without merge; still carried, fork-only. Configurable `compression.summary_instructions`. |
| [NousResearch/hermes-agent#90058](https://github.com/NousResearch/hermes-agent/pull/90058) | `fix/multiplex-session-cwd-profile-home` (deleted) | **Closed** 2026-09-02 without merge. Problem fixed by [#101242](https://github.com/NousResearch/hermes-agent/pull/101242); this branch's approach did not land. Branch removed from `FEATURE_BRANCHES`. |
| [NousResearch/hermes-agent#96053](https://github.com/NousResearch/hermes-agent/pull/96053) | `feat/telegram-plugin-callback-handlers` | **Closed** 2026-10-12 without merge; still carried, fork-only. Let plugins attach inline markup via `send()` metadata (callback registration landed in [#59217](https://github.com/NousResearch/hermes-agent/pull/59217)). |
