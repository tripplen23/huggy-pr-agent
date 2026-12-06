---
name: huggy-review
description: Run Huggy Engine v3 high-precision code review (`L<num>` diff annotation, Review-Shaped caller lookup, `AGENTS.md` compliance, and `>= 80` confidence filtering with separated Nitpicks) on local git branches or pull requests across any coding agent (Pi, Claude Code, Codex, Cursor, OpenCode). Use when asked to review local changes, review a branch, or pre-check a PR before pushing.
---

# Huggy Engine v3 Local Code Review

Portable across **Pi**, **Claude Code**, **Codex**, **Cursor**, and **OpenCode**.

## Workflow

1. **Prepare `L<num>` Diff & Scoped Rules**
   - If the `huggy_prepare_diff` tool is available (Pi extension), call it.
   - Otherwise, run the bundled zero-dependency Python helper relative to this skill directory (`../../scripts/fetch_pr_context.py`):
     ```bash
     python3 -c '
     import subprocess, sys
     sys.path.insert(0, "'"$(dirname "$0")"'" )
     '
     ```
     Or run `git -c core.quotePath=false diff $(git merge-base origin/HEAD HEAD 2>/dev/null || echo HEAD~1)` directly, skipping lockfiles and `.gitattributes` `linguist-generated` paths, and read root + ancestor `AGENTS.md` / `CLAUDE.md` / `REVIEW.md`.

2. **Review-Shaped Tool Loop (Max 3–4 Turns)**
   - **Turn 0 (Hypothesize):** Read the diff and form specific questions about callers, schemas, auth checks, state transitions, and `AGENTS.md` rules. Make zero exploratory calls.
   - **Turn 1 (Batch Discovery):** Batch all `grep` / `find` lookups for modified functions, types, routes, and config keys in a single parallel wave.
   - **Turn 2 (Batch Narrow Reads):** Batch narrow file reads (`offset` + `limit`) around the discovered call sites.

3. **Precision Gate (`0–100` Confidence), Ponytail Discipline & Two-Channel Output**
   - Review in strict priority order: **correct, safe, holds under expected load, tested, fast, lean**.
   - Require a concrete trigger case ("no case, no finding"); propose the smallest fix (prefer deleting code or reusing an existing helper in the repo); respect documented `shortcut:` / `ponytail:` limits unless expected load already exceeds them.
   - Drop (`< 65`): pre-existing untouched code, formatter/linter style opinions, hedged speculation, or rules not actually written in `AGENTS.md` / `CLAUDE.md`.
   - **Evidence grounding:** every cross-file, security, or rule-breach finding must cite the exact `path:line` caller/guard you read, or quote the `AGENTS.md` / `CLAUDE.md` rule; otherwise do not report it.
   - **Framework & security false-positive exclusions:** no React/JSX XSS in escaped text children (`{value}`, props, template literals) — flag only real sinks (`dangerouslySetInnerHTML`, `<iframe srcDoc>` without script-blocking `sandbox`, DOM `innerHTML`/`outerHTML`/`insertAdjacentHTML`, `javascript:`/`data:` URLs); a client-side UI check (hidden button, disabled form) is not proof that server auth is missing; operator-configured env vars, local CLI args, and trusted base-branch config are not attacker-controlled unless traced to an untrusted source (e.g. PR metadata/head content mapped into workflow `env:`); random UUIDv4/v7 IDs are not enumerable IDORs without a cited leak path; no memory-safety claims (buffer overflow, use-after-free) in memory-safe paths with no `unsafe` block, raw pointer, or native FFI/JNI/cgo/ctypes primitive (C# `unsafe`, Swift `UnsafePointer`, Zig, Go `unsafe.Pointer`/cgo stay in scope), and respect the repo's target language version (e.g. Go >= 1.22 loop-declared `:=` iteration variables only — an outer variable reassigned with `=` still shares one variable; Go >= 1.23 `time.Timer` GC).
   - Search generously, publish sparingly: collect up to ~12 real candidates, then publish only the highest-confidence defects (the Judge/truncation step keeps the strongest).
   - **Actionable Findings (`confidence >= 80`, `High` / `Medium`):** List first with exact `path:start-end`, concrete failure scenario, and drop-in fix.
   - **Nitpicks (`confidence 65–79`, `Low`):** Group separately in a brief **Nitpicks** section at the end so main findings stay noise-free.
