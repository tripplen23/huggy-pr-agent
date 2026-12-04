# SOTA PR Review Quality Research — Post-v1.13 Gap Analysis (`huggy-pr-agent`)

Primary-source review of **Alibaba Open Code Review (`alibaba/open-code-review`)**, **Qodo PR-Agent (`qodo-ai/pr-agent`)**, **CodeRabbit**, **Cursor Bugbot**, **Greptile**, **Ellipsis**, **Graphite Diamond**, and **Anthropic (`claude-code-security-review` + `claude-plugins-official`)**, benchmarked directly against `huggy-pr-agent` `v1.13.1`.

---

## 1. Baseline: What `huggy-pr-agent` (`v1.13.1`) Already Implements

Between `v1.7.0` and `v1.13.1`, Huggy already shipped all seven mechanisms from `docs/research-sota-pr-review.md`:

- **Two-phase Finder → Active Verification Judge** (`scripts/run_review.py`, `prompts/judge.md`) with `0–100` scoring (`>=80` inline, `65–79` Nitpicks, `<65` drop) and read-only repo tools (`read,grep,find,ls`).
- **Trusted base-branch rule pinning** (`scripts/fetch_pr_context.py:277`) reading root/ancestor `AGENTS.md`, `CLAUDE.md`, `REVIEW.md`, `.github/instructions/*.instructions.md` (`applyTo`), and `base:.gitattributes` (`linguist-generated`/`linguist-vendored`).
- **Two-channel `chill` vs `assertive` output** (`scripts/post_review.py:526`) + line-shift-resilient `<!-- pi id=... -->` fingerprints + content-anchored suggestion relocation + verified GraphQL auto-resolve.
- **Lead + Wingman blast-radius risk router** (`scripts/run_review.py:169-205`) + `deep` dual-lens passes (`logic` + `security`).
- **Mini codegraph caller map** (`scripts/fetch_pr_context.py:735-805`) + **Zero-DB Living Memory** (`.github/huggy-learnings.md` + GraphQL mining of `👎` and pushback cues across recent PRs) + **Failed CI CheckRun log excerpts**.

---

## 2. Primary-Source Findings From Market Reviewers

### A. `alibaba/open-code-review` (`ocr`, Go CLI)
- **Sources:** [`architecture.md`](https://github.com/alibaba/open-code-review/blob/main/pages/src/content/docs/en/architecture.md), [`grouping.go`](https://github.com/alibaba/open-code-review/blob/main/internal/agent/grouping.go), [`review_filter_task_user.md`](https://github.com/alibaba/open-code-review/blob/main/internal/config/template/prompts/review_filter_task_user.md), [`rule_docs/go.md`](https://github.com/alibaba/open-code-review/blob/main/internal/config/rules/rule_docs/go.md).
- **Version-aware & tool-aware language rule docs (80 files):** Each language rule doc explicitly suppresses compiler/linter duplicates (*"Do not duplicate findings that `go vet`, Staticcheck, `go test -race`, or the compiler determine reliably"*) and mandates **language-version verification** (e.g., checking `go.mod` before flagging loop-variable capture fixed in Go 1.22 or `time.Timer` GC fixed in Go 1.23) plus explicit *"Do not flag…"* escape clauses.
- **Metadata-only semantic grouping via integer indices:** `GROUPING_TASK` sends only `{index, path, status, +/-}` (never diff bodies) and asks the LLM to group related files by integer index (`maxFilesPerGroup = 10`), preventing cross-directory feature splits (`api/` + `db/` + `ui/`) with near-zero output tokens and deterministic fallback.
- **Protected-subject veto in post-filter:** `REVIEW_FILTER_TASK` forbids hasty dismissal of memory-safety, concurrency, linkage/declaration mismatch, or compatibility findings unless directly disproved by code.
- **Plan-free second round on high effort:** Round 2 injects `{{confirmed_comments}}` *without* Round 1's plan because an initial plan acts as a coverage ceiling once obvious issues are found.

### B. `qodo-ai/pr-agent` (`The-PR-Agent/pr-agent`)
- **Sources:** [`self_reflection.md`](https://github.com/qodo-ai/pr-agent/blob/main/docs/docs/core-abilities/self_reflection.md), [`pr_reviewer_prompts.toml`](https://github.com/qodo-ai/pr-agent/blob/main/pr_agent/settings/pr_reviewer_prompts.toml), [`output_models.py`](https://github.com/qodo-ai/pr-agent/blob/main/pr_agent/algo/output_models.py), [`inline_comment_dedup.py`](https://github.com/qodo-ai/pr-agent/blob/main/pr_agent/algo/inline_comment_dedup.py), `pr_agent/algo/deterministic_risk.py`, `pr_agent/algo/repo_context.py`, [`review.md`](https://github.com/qodo-ai/pr-agent/blob/main/docs/docs/commands/review.md).
- **Correction on `reflect_and_review`:** Deleted in `v0.51`; `/improve` now aliases `/review`. However, the historical `v0.34` reflect rubric remains useful for its explicit zero-score taxonomy (missing docstrings/type hints, questioning symbols defined outside the diff, verification-only prompts).
- **Confidence drop BEFORE `num_max_findings` truncation:** Low-confidence candidates are removed *before* applying the top-N finding cap so weak items never crowd out valid findings.
- **Three-state finding lifecycle (`active` / `resolved` / `dismissed`):** Distinguishes threads fixed by code changes (`resolved`) from threads closed by a human without changing the code (`dismissed` = implicit *won't fix*).
- **`deterministic_risk.py` (0-token linear scan):** Flags removed public function signatures on `-` lines, removed config defaults, destructive DDL (`DROP TABLE`, `TRUNCATE`, `REVOKE`), cache flushes, and sensitive path edits before any LLM call.
- **Trusted `@path` expansion in `AGENTS.md`:** Expands `@path/to/doc.md` imports up to 4 hops (20 files max) strictly from the default branch.
- **Unclippable HTML markers:** Truncates comment prose *before* appending `<!-- ... -->` dedup/state markers so 60k-char limits never destroy state tracking.

### C. CodeRabbit
- **Sources:** [Architecture](https://docs.coderabbit.ai/overview/architecture), [Tools](https://docs.coderabbit.ai/tools), [Context Engineering](https://www.coderabbit.ai/blog/the-art-and-science-of-context-engineering), [Learnings](https://docs.coderabbit.ai/knowledge-base/learnings), [Why Emojis Suck for RL](https://www.coderabbit.ai/blog/why-emojis-suck-for-reinforcement-learning), [Empirical Field Study (`arXiv:2607.03316`)](https://arxiv.org/abs/2607.03316), [Walkthroughs](https://docs.coderabbit.ai/pr-reviews/walkthroughs).
- **Linters/SAST as *hints*, never raw comments:** Runs available static analyzers using the repo's own config and feeds diff-scoped diagnostics into the LLM as hints to adjudicate, eliminating raw linter spam while preventing the **43.4% FP class** caused by the LLM misreading local syntax/types (`arXiv:2607.03316`).
- **Injected type/symbol definitions (~1:1 code-to-context):** Injects referenced type/interface definitions alongside changed hunks, cutting the **38.1% redundant-suggestion class** caused by missing inter-file visibility.
- **Implicit commit-outcome learning over emoji reactions:** Treats whether a flagged hunk was modified before merge (vs. resolved/merged untouched) as a stronger signal than `👎`, and redacts credentials (`***REDACTED***`) before persisting learnings.
- **Optional `review_details` transparency:** Collapses suppressed candidates + verification rationale into a `<details>` block rather than hiding all trace of what was checked.

### D. Cursor Bugbot, Greptile, Ellipsis & Graphite Diamond
- **Sources:** [Building Bugbot](https://cursor.com/blog/building-bugbot), [Greptile Graph Context](https://www.greptile.com/docs/how-greptile-works/graph-based-codebase-context), [How to Build a Code Review Agent](https://www.greptile.com/blog/how-to-build-a-code-review-agent), [Model Inversion](https://www.greptile.com/blog/model-inversion), [How We Built Ellipsis](https://www.nsbradford.com/blog/how-we-built-ellipsis), [Graphite Eval Case Study](https://www.braintrust.dev/customers/graphite), [CR-Bench (`arXiv:2603.11078`)](https://arxiv.org/abs/2603.11078), [Martian Code Review Bench](https://github.com/withmartian/code-review-benchmark).
- **Diff-order shuffling across parallel passes (Bugbot):** Randomizing file order across parallel passes breaks positional attention bias; combined with majority bucketing + an adversarial validator, this raised Bugbot's resolution rate from **52% → 70%+** and doubled resolved bugs/PR (`0.2 → 0.5`).
- **Git revert/bugfix archaeology (Greptile):** Surfacing recent `fix`/`revert`/`hotfix` commits on touched files reveals non-obvious historical invariants and prevents regressions.
- **Automatic Model Inversion (Greptile):** Reviewing AI-authored PRs (`Co-authored-by: Claude` / `Codex` / `Cursor`) with a *different* model family catches **~10% more high-severity bugs**.
- **Mandatory Evidence Anchors for Filtering (Ellipsis):** Requiring candidate generators to attach concrete `file:line` evidence snippets makes downstream hallucination filtering substantially sharper.
- **Online/Offline Resolution-Rate & F0.5 Evaluation (Bugbot + Martian + Graphite):** Prompt tweaks frequently regress real precision or SNR (`CR-Bench` showed naive reflection dropped SNR from `5.11` to `1.95`); `--dry-run` JSON output + a 30-PR golden benchmark are mandatory before prompt hill-climbing.

### E. Anthropic (`claude-code-security-review` & `pr-review-toolkit`)
- **Sources:** [`findings_filter.py`](https://github.com/anthropics/claude-code-security-review/blob/main/claudecode/findings_filter.py), [`claude_api_client.py`](https://github.com/anthropics/claude-code-security-review/blob/main/claudecode/claude_api_client.py), [`silent-failure-hunter.md`](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/pr-review-toolkit/agents/silent-failure-hunter.md).
- **17 Precedent-Based Security Exclusions:** Eliminates classic LLM security FPs: React `.tsx`/`.jsx` XSS without `dangerouslySetInnerHTML`, missing auth checks in client-side TS/JS, treating `env` vars or CLI flags as untrusted attacker input, treating UUIDs as enumerable IDORs, or flagging memory safety outside C/C++/Rust `unsafe`.
- **Aspect-routed `silent-failure-hunter`:** When error-handling (`catch`/`except`/`if err != nil`/fallbacks) changes, requires enumerating the exact unexpected error classes hidden by broad handlers.

---

## 3. Top 10 Actionable Upgrades for `huggy-pr-agent` (Preserving All Core Invariants)

All items below preserve **zero Python third-party dependencies** and **strict `GH_TOKEN` isolation**:

| Priority | Upgrade | Target Files in Huggy | Expected Effect |
| :--- | :--- | :--- | :--- |
| **P0.1** | **Version-Aware Language Rules + Framework/Security Precedent Exclusions** (read `go.mod`/`package.json`/`pyproject.toml`/`Cargo.toml` versions; add Anthropic's security precedents & escape clauses) | `scripts/fetch_pr_context.py` (`LANGUAGE_RULES`), `prompts/judge.md` | Cuts framework/version & security false positives immediately at ~0 extra cost |
| **P0.2** | **Decouple Finder Candidate Cap (`12`) from Publish Cap (`8`) + Enclosing-Function Excerpts & `Evidence:` Anchors for Judge** (plus `thinking=medium` when `High`/security candidates exist) | `prompts/review.md`, `prompts/judge.md`, `scripts/run_review.py` | Prevents dropped FPs from starving real bugs #9–12; gives Judge full function context instead of `±10` lines |
| **P0.3** | **0-Token Deterministic Risk & Breaking-Change Pre-Scanner** (removed public signatures on `-` lines, destructive/locking SQL DDL, removed config/env defaults) | `scripts/fetch_pr_context.py` | 100% recall on breaking signature/DDL/config removals in `<10ms` |
| **P0.4** | **Diff-Scoped Static Analyzer / Compiler Hints (`review_lint_cmd` or auto-detected `ruff`/`tsc`/`go vet`/`py_compile`/`actionlint`, no `GH_TOKEN`)** fed as hints to `<pr_context>`, never raw comments | `action.yml`, `scripts/fetch_pr_context.py` | Catches syntax/type bugs even while GitHub Actions CI is still `IN_PROGRESS` |
| **P1.1** | **Richer Stdlib Codegraph (`ast` for Python + class methods/routes/types) & Referenced Type Definition Injection** | `scripts/fetch_pr_context.py` (`extract_changed_symbols`, `build_downstream_caller_map`) | Catches cross-file method/DTO mismatches missed by the current 5 regexes |
| **P1.2** | **Git Bugfix/Revert Archaeology on Touched High-Risk Files** (`git log base-tip -n 5 --grep="fix\|revert\|hotfix"`) | `scripts/fetch_pr_context.py` | Surfaces hidden historical invariants; prevents reintroducing fixed bugs |
| **P1.3** | **Metadata-Only Integer-Index Semantic Bundling** for `>8` file PRs (with deterministic fallback) + **Diff-Order Shuffling** in `deep` mode | `scripts/run_review.py` (`bundle_review_files`) | Keeps cross-directory `api + service + migration + UI` slices in the same bundle |
| **P1.4** | **Aspect-Triggered Micro-Checklists (`silent-failure-hunter`, `migration-lock`) + Automatic Model Inversion** on `Co-authored-by:` AI PRs | `scripts/fetch_pr_context.py`, `scripts/run_review.py` | +~10% high-severity bug recall on AI-authored PRs; sharper catch-block audits |
| **P2.1** | **Three-State Thread Lifecycle (`OPEN` / `RESOLVED_FIXED` / `DISMISSED_UNCHANGED`) + Trusted `base` `@path` Rule Imports + Unclippable Markers + Credential Redaction in Learnings** | `scripts/fetch_pr_context.py`, `scripts/post_review.py` | Learns from silent human dismissals (resolved without code edit); supports modular `@docs/...` in `AGENTS.md` |
| **P2.2** | **`--dry-run` JSON Mode, Optional `<details>Review Details</details>` Audit Trail, & 30-PR Golden F0.5 Eval Script** | `scripts/run_review.py`, `scripts/post_review.py`, `tests/` | Enables measurable precision/recall hill-climbing without regressing SNR |
