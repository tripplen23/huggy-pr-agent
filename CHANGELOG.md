# Changelog

All notable changes to `huggy-pr-agent` are documented in this file.

## [1.14.0] - 2026-12-03

### Added
- **Air-Gapped Diff-Scoped Static & Syntax Hints (`scripts/run_review.py`, `action.yml`, `README.md`)**: validates changed Python files with an in-process `compile(..., "exec", dont_inherit=True)` (it parses and byte-compiles in memory, executes no PR code, imports nothing from `sys.path`/`py_compile.py`/`sitecustomize.py`/`.pth`, and writes no `.pyc`) and runs auto-detected local analyzers (`ruff --isolated`, `actionlint`, `shellcheck`) or the optional `review_lint_cmd` in a dedicated credential-free `--collect-hints` step (its `env:` omits the Action-managed `GH_TOKEN`/`PI_API_KEY`/`PI_GCP_CREDENTIALS_JSON` inputs, the known provider credential names in `CREDENTIAL_ENV_KEYS` + `PI_API_KEY_ENV` are checked before any built-in analyzer is spawned, `review_lint_cmd` runs exclusively as unprivileged `nobody` via `sudo -n` from a staging directory that carries no world bits and is skipped when that sandbox is unavailable, and the worktree plus the `$RUNNER_TEMP/pi-action` scripts are restored strictly afterward), feeding diagnostics within `±3` lines of changed diff hunks into `<pr_context>` as reviewer hints rather than raw lint spam. External probes are refused while the parent still holds live credentials, and a missing `diff.patch` now fails the review instead of publishing a false "looks good".
- **Judge Budget & Coverage Honesty (`scripts/run_review.py`)**: `--dry-run` guarantees the Judge pass at least `240s` instead of inheriting an exhausted find-wave budget, an interrupted Judge pass now marks the review as partial coverage (`"partial_coverage": true` in `--json-out`), and `--json-out` reports real Judge confidence (`null` instead of a fabricated `80` when a candidate was never verified).
- **0-Token Deterministic Risk Scanner & Aspect Micro-Checklists (`scripts/fetch_pr_context.py`)**: scans diffs in `O(n)` linear time for removed/altered public function signatures, destructive or lock-prone SQL DDL (`DROP`, `TRUNCATE`, `ALTER TABLE ... NOT NULL` without `DEFAULT`, `CREATE INDEX` without `CONCURRENTLY`), dropped environment defaults, and injects targeted `Silent-Failure Audit` checks when error/fallback handlers change.
- **Version-Aware Language Rules, Security Precedents & Enclosing-Function Judge (`scripts/fetch_pr_context.py`, `scripts/run_review.py`, `prompts/review.md`, `prompts/judge.md`)**: extracts sanitized stack versions from `go.mod`, `package.json`, `pyproject.toml`, and `Cargo.toml`, adds framework/security false-positive precedents (React JSX auto-escaping, client-side UI vs server auth, trusted CLI/env config, UUID non-enumerability, Go >=1.22/1.23 semantics) and a Protected-Subject tool mandate, expands Judge ground-truth excerpts to enclosing functions (`<= 72` lines) with adaptive `thinking=medium` on `High`/security candidates, and decouples Finder candidate ceiling (`12`) from confidence-ranked published cap (`8`).
- **Python `ast` Codegraph, Trusted `@path` Rule Imports, Git Bugfix Archaeology & Automatic Model Inversion (`scripts/fetch_pr_context.py`, `scripts/run_review.py`, `scripts/post_review.py`)**: parses modified Python classes/methods via stdlib `ast` with referenced type-definition snippets, expands `@path/to/doc.md` imports up to 4 hops strictly from the trusted `base` ref, surfaces recent `fix`/`revert`/`hotfix` git history on touched files, mines team learnings strictly from explicit signals (a `👎` reaction or a `PUSHBACK_CUE_RE` maintainer reply, with 8-pattern credential redaction), swaps cross-family `wingman_model` into Lead/Judge on AI-authored PRs (`Co-authored-by:` / `claude/*` / `codex/*`), reverses file order in `deep` security passes, preserves HTML markers + nested `<details>`/fences under truncation, attributes resolved threads to `<sha7>`, and adds `--dry-run` / `--json-out`.

### Fixed
- **`review_lint_cmd` Runs Only Inside the Unprivileged `nobody` Sandbox (`scripts/run_review.py`, `README.md`, `CHANGELOG.md`)**: a custom `review_lint_cmd` is PR-controlled shell, so when the `sudo -n -u nobody` sandbox cannot be probed on the host it is now skipped with a `[static-hints] Skipping custom review_lint_cmd: unprivileged 'nobody' sandbox is unavailable on this host.` diagnostic instead of falling back to the credential-holding `runner` user (whose `/proc/<collector-pid>/environ` and `$HOME` state would expose custom-named caller workflow secrets). Trusted runner binaries (`ruff --isolated`, `actionlint`, `shellcheck`) and the in-process compiler never execute PR code and keep working. Throwaway-directory cleanup failures are now reported on stderr instead of being swallowed by a bare `pass`.
- **Compile-Time Python Validation & Space-Safe Diagnostics (`scripts/run_review.py`)**: changed Python files are validated with `compile(raw_bytes, rel, "exec", dont_inherit=True)` instead of `ast.parse`, which additionally catches compile-time-only `SyntaxError`s (`return`/`break` outside a legal scope) while still executing nothing and writing no bytecode. In-process diagnostics are kept in a structured `list[tuple[str, int, str]]` and merged with parsed tool output instead of being formatted into `raw_chunks` and re-parsed, so filenames containing spaces (`src/bad name.py`) are reported correctly.
- **Non-Fatal Optional Hint Collection With Strict Script & Worktree Restoration (`action.yml`)**: `/tmp` exhaustion in `mktemp` / `cp -a . "$lint_ws/"` or a non-zero `--collect-hints` can no longer abort the PR review — hint collection is wrapped so a failure writes a `warning: static hint collection failed; continuing without hints` message and an empty `$RUNNER_TEMP/static-hints.md`, while `cleanup_hints` still fails the step when the trusted `$RUNNER_TEMP/pi-action` scripts cannot be restored. `cleanup_hints` now re-stages from the external `$ACTION_PATH` scripts/prompts when the action is not `uses: ./`, falling back to the read-only `pi-action-pristine` snapshot only for in-repo actions (whose `custom_lint_cmd` can only ever run as `nobody`). A failed script restoration no longer `exit`s before cleanup: it sets `restore_failed` so `pi-action-pristine` is still deleted and the throwaway `/tmp` staging copy is still removed (via `sudo -n rm -rf` when root-owned) before the step exits non-zero, and the non-sandbox branch's `git checkout -- . && git clean -ffd -q` are strict (fail `cleanup_hints`) instead of being silenced with `2>/dev/null || true`, so a lint tool can never leave a dirty checkout behind for the review/fix steps.
- **Private `/tmp` Hint Staging Directory (`action.yml`)**: the throwaway worktree used for the `sudo -n -u nobody` lint sandbox is no longer `chmod -R a+rX` (world-readable). It is handed to `nobody`'s own single-member group with `u+rwX,g+rX,o-rwx`, so only the runner user and the unprivileged sandbox can read the staged repository source and another local user on a shared self-hosted runner cannot.
- **Header-Only Partial-Coverage Banner (`action.yml`)**: the publish step detects an existing `> ⚠️ **Judge pass interrupted` banner only in the lines **above** the first `### ` finding heading, so neither prose in a quoted finder comment nor a code sample inside a finding body can suppress the top-level partial-coverage warning.
- **Diff-Scanner Path & Statement Correctness (`scripts/fetch_pr_context.py`)**: diff scanners decode git C-style quoted header paths with a stdlib `unquote_git_path` helper (`"b/src/A \342\200\224 B.py"` → `src/A — B.py`), keep the old path for deleted files (`--- a/src/api.py` + `+++ /dev/null`), so removed public signatures are reported again; `NOT NULL` adds are judged per `ADD` clause (`ADD COLUMN a int DEFAULT 0, ADD COLUMN b text NOT NULL` still trips, `… NOT NULL DEFAULT ''` does not); DDL in non-`.sql` migrations is only read out of strings actually passed to `execute`/`run_sql`/`RunSQL`/`raw`/`sql` (the line-substring quote-prefix fallback is gone, so docstrings/log lines never trigger and `op.execute("CREATE INDEX CONCURRENTLY …")` is never reclassified), and multi-line `.sql` statements overlapping an added hunk line (`ALTER TABLE users` / `  ADD COLUMN plan text NOT NULL;`) are assembled (`<= 4096` chars) before probing while pure-context statements stay silent.
- **Manifest & Rule-Fence Robustness (`scripts/fetch_pr_context.py`)**: `safe_version` keeps Python wildcard prefixes (`==3.11.*`, `!=3.10.*`) and `===` atoms; `Cargo.toml` resolves `rust-version`/`edition` independently through `[package]` → `[workspace.package]` inheritance (`edition.workspace = true`, `edition = { workspace = true }`, virtual workspace manifests) instead of reporting the literal `true`; and `@path` rule imports track GFM fence character *and* length, so a 3-backtick line inside a 4-backtick block neither closes it nor re-enables imports.
- **No Dismissal Inference From `isOutdated` (`scripts/fetch_pr_context.py`)**: team learnings come strictly from explicit `👎` reactions and pushback replies (a mid-sentence `Good catch — fixed in abc123` now counts as an acknowledgment via a word-boundary `FIXED_ACK_RE.search`), and `format_pr_context` labels resolved threads neutrally as `RESOLVED` — `isOutdated` never meant "no fix landed" (a fix often lands in a caller file).
- **Honest Judge Coverage & Thread Labels (`scripts/run_review.py`)**: an acknowledged resolved thread (`Fixed in <sha>`, `Pushed <sha>`, `Done`, `Addressed in`) is now labelled `[RESOLVED]` rather than `[RESOLVED — code unchanged / dismissed]`, matching `fetch_pr_context.format_pr_context`. Candidates the Judge never decided on no longer receive a fabricated `confidence: 70` (which also leaked into `--json-out`) — they are ranked via a separate `_rank_confidence` and reported as `confidence: null`. A truncated Judge answer that omits any candidate index now sets `judge_failed` (`has_partial` / `"partial_coverage": true`) instead of being treated as full coverage, and `--collect-hints` always writes `$RUNNER_TEMP/static-hints.md` (even when `diff.patch` is missing) so `main()` never falls back to in-process collection while model credentials are live.
- **Disposable `git archive HEAD` Hint Export in Both Flows (`action.yml`, `README.md`)**: both `--collect-hints` steps now stage through one `stage_tracked_checkout()` helper — `git archive --format=tar HEAD | tar -x -C "$lint_ws/src"` into a fresh `mktemp -d` under `/tmp` (under `set -euo pipefail`, so `pipefail` fails the staging when *either* `git archive` or `tar` fails) — replacing `cp -a . "$lint_ws/src/"` + `rm -rf "$lint_ws/src/.git"`. Only tracked `HEAD` files are exported, so `.git` and untracked/ignored runner files (e.g. a persistent self-hosted runner's `.env`) are never staged, and the export is `u+rwX,g+rX,g-w,o-rwx` (an explicit `g-w` strip keeps `nobody` at `r-x`/`r--` even for a `0664` file). The non-sandbox path no longer runs inside `$GITHUB_WORKSPACE` at all, so the `dirty_before` / `git checkout -- .` / `git clean -ffd` dance is gone and uncommitted or caller-prepared files survive by construction. `cleanup_hints` also guards `rm -rf "$RUNNER_TEMP/pi-action-pristine"` (`restore_failed=1` on failure) so `set -e` can never abort the trap before `$lint_ws` is removed.
- **Single-Pass Static-Hint Line & Character Budget (`scripts/run_review.py`)**: `collect_diff_static_hints` applies `STATIC_HINT_MAX_LINES` and `STATIC_HINT_MAX_CHARS` in one pass, so a dozen oversized diagnostics no longer fill every line slot and starve a shorter later diagnostic that still fits the character budget.

## [1.13.1] - 2026-11-20

### Fixed
- **Move `review.md` Artifact Out of Repository Worktree & Clean Self-Hosted Runner Slots (`action.yml`, `scripts/run_review.py`, `scripts/post_review.py`)**: writes and reads generated `review.md` exclusively under `$RUNNER_TEMP/review.md` (never inside the repository checkout, protecting repos that track `review.md`/`REVIEW.md` and preventing `git add -A` from staging review artifacts) and cleans non-ignored untracked files (`git clean -ffd` while preserving `.gitignore`d `node_modules`) + fetches into `refs/remotes/pr-head` before `git checkout -f -B pr-head` on persistent multi-slot self-hosted runners.

## [1.13.0] - 2026-11-19

### Added
- **Coalesced Parallel `@huggy` / `@pi` Multi-Comment Fix Swarm & Test-Gate Self-Repair (`scripts/prepare_command.py`, `scripts/run_fix.py`, `scripts/post_progress.py`, `action.yml`)**: coalesces all unanswered `@huggy` / `@pi` / `/fix` comments across open PR review threads and comments into a single batch (so multi-comment PR reviews never lose items to GitHub Actions' 1-pending concurrency cap, and duplicate queued runs exit in 0 tokens via `already_handled=true`), merges same-file edits while running disjoint-file fixes concurrently across the Lead + Wingman worker pool (`ThreadPoolExecutor`), runs `setup_cmd` and `verify_cmd` once (with 1 automatic Lead repair pass if `verify_cmd` fails), commits and pushes atomically, and updates + auto-resolves every addressed thread in parallel.
- **Active Verification Judge (`scripts/run_review.py`, `prompts/judge.md`)**: equips `--phase judge` with read-only repository tools (`read,grep,find,ls`) and an explicit base-branch policy trust boundary so the Judge verifies claims extending beyond the 20-line excerpt against real files and callers before keeping findings.
- **Zero-DB Living Team Memory (`scripts/fetch_pr_context.py`, `scripts/run_review.py`)**: combines optional `.github/huggy-learnings.md` from `base-tip` with automatic GraphQL mining of recent closed/merged PR review threads where maintainers reacted `👎` or pushed back (*"intentional"*, *"by design"*, *"wontfix"*), feeding `<team_learnings>` to both Finders and Judge.
- **Mini Codegraph Downstream Caller Map (`scripts/fetch_pr_context.py`)**: extracts modified public/exported declarations from the PR diff and attaches external `file:line` call sites outside the PR diff (`Downstream Callers of Modified Symbols`) into `<pr_context>`.

## [1.12.3] - 2026-11-16

### Added
- **Desk Plant in Review Status Animation (`assets/huggy-reviewing.svg`, `scripts/post_progress.py`, `README.md`)**: widens the desk scene to `232x112` (`58x28` at `4px` pixel grid) to place a 16-bit terracotta pot and V-split green sprout (`#86EFAC` / `#4ADE80` / `#22C55E`) with a subtle breeze sway beside Huggy's laptop.

## [1.12.2] - 2026-11-16

### Fixed
- **Exact `head.sha` Line Resolution When Target Branch Moves Ahead (`action.yml`, `scripts/post_review.py`)**: checks out `pull_request.head.sha` and diffs against `git merge-base base-tip HEAD` instead of `refs/pull/<pr>/merge` (`HEAD^1..HEAD`), eliminating `HTTP 422 "Line could not be resolved"` line-number drift when new commits land on the target branch after a PR opens (while continuing to read trusted rubrics, `.github/pi-review-prompt.md`, and `.gitattributes` from `base-tip`). `submit_inline_comments()` also pins `"commit_id": head_sha` and retries individual comments if a multi-comment batch `POST` returns `422`.

## [1.12.1] - 2026-11-14

### Fixed
- **Polished Coffee-Sip Choreography & Zero-Ghosting SMIL (`assets/huggy-reviewing.svg`)**: re-choreographs `huggy-reviewing.svg` into a smooth 36-beat (`6.12s`) pixel-art loop — brisk typing, a clear pause on the home row, glancing left and reaching across to grip the mug handle on the desk, lifting to mouth height below the sunglasses, tilting the mug + head `1px` back to sip with rising steam, setting the mug back down on the desk, and returning the hand to resume typing — driven by discrete `visibility` (`begin="0s"`) with explicit base `visibility` matching each layer's first beat so browsers never alpha-blend overlapping layers.

## [1.12.0] - 2026-11-14

### Added
- **Google Cloud Self-Hosting Guides & Turnkey Templates (`docs/self-hosting-gcp.md`, `examples/gcp/`)**: documents and ships ready-to-run templates for both **Option A (Dedicated GCE VM Multi-Slot Runner, `examples/gcp/gce-setup.sh`)** and **Option B (Serverless Scale-to-Zero Ephemeral Runners on Cloud Run Jobs, `examples/gcp/cloud-run/`)** — keeping GitHub-hosted `runs-on: ubuntu-latest` as the zero-config default while letting high-volume private orgs eliminate GitHub Actions minute usage on GCP Startup Credits with a 1-line `runs-on:` switch.

## [1.11.1] - 2026-11-13

### Fixed
- **Verified GraphQL `resolveReviewThread` & Ephemeral Fetch Auth (`scripts/post_review.py`, `scripts/fetch_pr_context.py`, `action.yml`)**: inspects GraphQL `errors` and `thread.isResolved` before counting threads as resolved, uses `persist-credentials: false` + ephemeral `-c http.<server>/.extraheader` + `FETCH_HEAD` cleanup so `GH_TOKEN` never persists on disk during `Run Pi`, and reads `.gitattributes` from `base` via `GIT_ATTR_SOURCE=base`.
- **Provisional `review.md` on `--phase find` (`scripts/run_review.py`)**: writes a provisional `review.md` before handing off to `--phase judge` so `post_review.py` never fails if the Judge step is skipped or interrupted, and preserves `Security: Needs attention` on `nits` verdicts.
- **Ambiguous Fingerprint & Security Badge Handling (`scripts/post_review.py`)**: avoids cross-line overwrites or premature thread resolution when two findings in the same file share a fingerprint, and displays a distinct `nits · security` alert badge when security attention is flagged without High-severity findings.

## [1.11.0] - 2026-11-13

### Added
- **Multi-Act Review Animation with Coffee-Sip Loop (`assets/huggy-reviewing.svg`)**: `huggy-reviewing.svg` now runs a 24-beat (`6.72s`) discrete pixel-art loop — brisk typing on the laptop with a porcelain mug resting on the desk, followed by an occasional stoic coffee sip before returning to the keyboard.
- **Expressive Verdict Header Icons & Colored Verdict Badges (`assets/huggy-good.svg`, `assets/huggy-serious.svg`, `scripts/post_review.py`)**: the finished `Review by Huggy` header now adapts to the outcome at a glance — cheerful smile + emerald badge on `looks good` / `nits`, stoic neutral + amber badge on `Medium` `needs changes`, and furrowed V-brows with crimson lens glint + red alert badge whenever `High` or security findings are present.

## [1.10.0] - 2026-11-13

### Added
- **Full-Lifecycle 16-Bit Pixel-Art Live Animations (`assets/huggy-{judging,fixing,testing,thinking,blocked}.svg` + `scripts/post_progress.py`)**: live animated status cards now cover every stage of Huggy's workflow — transitioning from `huggy-reviewing.svg` to `huggy-judging.svg` during the precision Judge pass, from `huggy-fixing.svg` to `huggy-testing.svg` when `@huggy` runs `verify_cmd`, showing `huggy-thinking.svg` on `/ask` & `/describe`, and displaying `huggy-blocked.svg` on guarded-boundary refusals — before replacing themselves cleanly in-place once finished.
- **Pi Marketplace Hero Card (`assets/pi-marketplace-card.png`)**: custom `1280x720` pixel-art gallery thumbnail for `pi.dev/packages/huggy-pr-agent`, plus animated pixel-art walkthroughs across `README.md`.
- **Two-Phase Split Execution (`--phase find` / `--phase judge`)**: updates the PR review banner to the Judge pass between bundle discovery and verification while keeping `GH_TOKEN` strictly isolated from every Pi invocation step.

## [1.9.0] - 2026-11-12

### Added
- **Lead + Wingmen Parallel Worker Pool & Blast-Radius Risk Router (`wingman_model` + `scripts/run_review.py`)**: computes best-effort reverse-import blast radius (`compute_blast_radius`) and domain criticality (`migrations/`, `auth`, `billing`, `security`, `contracts`, `api/v1`) before dispatching bundles so the highest-risk bundle and Judge pass run Lead-first on `model` (e.g. `google-vertex/gemini-4-carbon`) while parallel sibling bundles run concurrently on `wingman_model` (e.g. `google-vertex/gemini-4-argon`), falling back to `fallback_model` only on failure/timeout.
- **Line-Shift-Resilient Thread Fingerprints & Multi-Comment Auto-Resolve (`scripts/post_review.py`)**: embeds `<!-- pi id=<hash> -->` markers so open findings survive line shifts across pushes, auto-resolves fixed threads even after developer/agent replies (while preserving open human questions), and respects `👎` downvoted suggestions across re-runs.
- **`🤖 Prompt for AI Agents` Handoff Block**: automatically attaches a collapsible agent-ready fix prompt on `High`/`Medium` inline findings that span multiple lines/files and cannot be committed as a 1-click `suggestion`.
- **Direct Target Issue Extraction & `huggy:deep` Label Trigger (`scripts/fetch_pr_context.py`)**: extracts direct target issues from branch names (`feat/123-...`), PR titles, and `Closes/Fixes` lines, and automatically enables `deep` dual-lens review when a PR carries the `huggy:deep` or `review:deep` label.
- **Ponytail Senior-On-Call Discipline & Anti-Hedging Gate (`prompts/review.md`, `prompts/judge.md`)**: calibrates scale findings against expected load, prioritizes smallest fixes (preferring deletion/reusing existing repo helpers over new abstractions), respects documented `shortcut:` / `ponytail:` limits, and filters out speculative hedging and self-contradictory rambling.

## [1.8.0] - 2026-11-12

### Added
- **First-class Pi Package (`package.json` + `extensions/huggy.ts` + `pi-prompts/huggy-review.md`)**: installable via `pi install git:github.com/tripplen23/huggy-pr-agent` or `pi install npm:huggy-pr-agent` (`pi-package` gallery metadata included). Adds `/huggy review [base]`, `/huggy review deep [base]`, `/huggy setup`, `/huggy sync`, and the `huggy_prepare_diff` tool inside Pi.
- **Portable Cross-Harness Review Skill (`skills/huggy-review/SKILL.md`)**: brings Engine v3 local branch review to Claude Code, Codex, Cursor, Windsurf, OpenCode, and Pi via `npx skills add tripplen23/huggy-pr-agent`.
- **1-Click Update Sync (`examples/dependabot.yml` + `/huggy sync`)**: supports both automatic zero-click updates via `@v1` and 1-click merge PRs via Dependabot / Renovate when pinning `@v1.x.y`.

## [1.7.2] - 2026-11-12

### Fixed
- **Adaptive Timeout Step-Down (`scripts/run_review.py`)**: steps `thinking` down to `low` after a wall-clock `TimeoutExpired` and degrades the final fallback pass to `--no-tools` diff-only review with a reserved 300s budget so dense multi-endpoint bundles never time out across all attempts.
- **Balanced Bundle Sizing**: tightened default bundle limits to `8 files / 1,100 changed lines` to avoid lopsided bundles on medium-large PRs.

## [1.7.1] - 2026-11-12

### Changed
- **Minimal Dark/Light Wordmark Lockup (`assets/banner-dark.svg`, `assets/banner-light.svg`)**: clean `<picture>` hero adapting automatically to GitHub Dark and Light themes.

## [1.7.0] - 2026-11-12

### Added
- **Engine v3 Precision Judge (`0–100` confidence, `>= 80` inline cutoff)**: verifies findings against ground-truth code and base-branch `AGENTS.md` + path-scoped rules, enforcing 7 Hard Exclusions and demoting `65–79` items to `Low`.
- **Two-Channel `chill` vs `assertive` Output (`review_profile: chill` default)**: posts `High`/`Medium` defects inline and collapses `Low` items inside `<details><summary>🧹 Nitpicks</summary>`.
- **Base-Branch Path-Scoped Rules & `.gitattributes` Gate**: collects ancestor `AGENTS.md`/`CLAUDE.md`/`REVIEW.md` and `.github/instructions/*.instructions.md` (`applyTo` globs with brace expansion), and skips `linguist-generated` / `linguist-vendored` files.
- **Failed CI Check Log Excerpts & Content-Anchored Suggestion Relocation**: extracts `##[error]` lines from failing head-commit GitHub Actions jobs and repairs `1–5` line drift on `suggestion` blocks.
- **Dual-Lens Deep Mode (`review_depth: deep` / `/review deep`)**: runs parallel Logic/Callers and Security/Spec passes merged through the Judge.

## [1.6.3] - 2026-11-12

### Added
- **Rebrand to Huggy PR Agent (`tripplen23/huggy-pr-agent`)**: stoic 16-bit pixel-art reviewing indicator (`assets/huggy-reviewing.svg`, shown only while running) and static `Review by Huggy` icon (`assets/huggy-icon.svg`). Supports both `@huggy`/`/huggy` and `@pi`/`/pi` triggers.
- **Native Google Vertex AI & Cross-Provider Failover**: `gcp_project`, `gcp_location`, and `gcp_credentials_json` inputs with automatic `pi update --models` catalog caching.
- **Agent Installation Playbook (`INSTALL.md` + `skills/setup-huggy-pr-agent/SKILL.md`)**: 1-prompt agent setup for any repository.

## [1.5.1] - 2026-11-11

### Added
- **Smart Parallel Bundling for 10k+ LOC PRs, Fact-Checker Judge Pass & Linked Issues (`#4`, `#5`)**: counterpart file bundling, adaptive timeouts, GraphQL `closingIssuesReferences`, collaborator write-access verification (`/collaborators/{username}/permission`) for concealed org members, and rich inline diff context in `.pi-fix-request.md`.
