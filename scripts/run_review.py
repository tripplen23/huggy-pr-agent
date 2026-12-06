#!/usr/bin/env python3
"""Orchestrate single- or multi-bundle parallel Pi PR reviews + Judge verification pass."""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import fetch_pr_context  # noqa: E402
import post_review  # noqa: E402

GENERIC_FILENAMES = {
    "index",
    "main",
    "mod",
    "lib",
    "route",
    "page",
    "layout",
    "actions",
    "types",
    "schemas",
    "schema",
    "utils",
    "helpers",
    "config",
    "constants",
    "client",
    "server",
}
COUNTERPART_PREFIX_RE = re.compile(r"^(?:tests?|specs?)[._-]", re.I)
COUNTERPART_SUFFIX_RE = re.compile(
    r"(?:[._-](?:test|tests|spec|specs|mock|mocks|view|schema|schemas|types|contract|contracts|dto)|Tests|Test|Spec)$"
)
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
HIGH_RISK_PATH_RE = re.compile(
    r"(?:^|/)(?:migrations?|auth|sign-in|session|billing|stripe|payments?|security|"
    r"permissions?|guards?|contracts?|outreach|booking|api/v\d+|\.github/workflows|"
    r"Dockerfile|docker-entrypoint|action\.ya?ml)(?:/|\.|$|-|_)",
    re.I,
)
LOW_RISK_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?|docs?|examples?|fixtures?)(?:/|$)|\.(?:md|mdx|txt|svg|png|jpg|css)$",
    re.I,
)
SELF_RETRACTION_RE = re.compile(
    r"\b(?:wait,\s+actually|on second thought,\s+(?:this|it)\s+is\s+(?:safe|fine|already)|actually,\s+looking closer,\s+(?:this|there)\s+is\s+no)\b",
    re.I,
)


# Strict allowlist for local static-analysis subprocesses: ZERO tokens, keys, or credentials.
# `HOME`, `TMPDIR`, `RUNNER_TEMP`, and the tool cache vars are NOT inherited: they are redirected into a
# throwaway directory per call so `$RUNNER_TEMP/pi-gcp-sa-*.json` and `$HOME/.config/gcloud` are unreachable.
STATIC_HINT_ENV_KEYS = ("PATH", "LANG", "LC_ALL")
STATIC_HINT_ISOLATED_ENV_KEYS = ("HOME", "TMPDIR", "XDG_CACHE_HOME", "RUFF_CACHE_DIR", "PYTHONDONTWRITEBYTECODE")
STATIC_HINT_ADJACENT_LINES = 3
STATIC_HINT_MAX_LINES = 12
STATIC_HINT_MAX_CHARS = 2000
STATIC_HINT_MAX_PY_BYTES = 1_000_000
# Any of these being non-empty means the current process still holds live credentials, so it must not
# hand control to an external `PI_REVIEW_LINT_CMD` (which would inherit them via `/proc/$PPID/environ`).
CREDENTIAL_ENV_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "PI_API_KEY",
    "PI_GCP_CREDENTIALS_JSON",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_API_KEY",
    "CLOUDSDK_AUTH_ACCESS_TOKEN",
    "GOOGLE_OAUTH_ACCESS_TOKEN",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENCODE_API_KEY",
)
SCOPE_HEADER_RE = re.compile(
    r"^\s*(?:async\s+def|def|func|function|export|pub\s+fn|fn|class)\b"
)
DIAG_LINE_RE = re.compile(
    r"^(?P<path>[^\s*?\"<>|]+?):(?P<line>\d+)(?::(?P<col>\d+))?[:,]?\s+(?P<msg>\S.*)$"
)
PYCOMPILE_FILE_RE = re.compile(r'File "(?P<path>[^"]+)", line (?P<line>\d+)')
ERROR_LINE_RE = re.compile(r"^[A-Za-z_]*(?:Error|Exception):\s*")


SOURCE_CODE_EXTS = (
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mts",
    ".cts",
    ".py",
    ".go",
    ".rs",
    ".swift",
    ".java",
    ".kt",
    ".rb",
    ".php",
    ".cs",
    ".c",
    ".cc",
    ".cpp",
    ".h",
)


def is_production_source_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    return bool(norm) and norm.endswith(SOURCE_CODE_EXTS) and not bool(LOW_RISK_PATH_RE.search(norm))


def import_needle_for_path(path: str) -> str | None:
    """Derive a concise import substring (`research/guards`, `post_review`) to estimate reverse-import blast radius."""
    norm = path.replace("\\", "/").strip("/")
    if not norm or LOW_RISK_PATH_RE.search(norm):
        return None
    no_ext = re.sub(r"\.[a-zA-Z0-9]+$", "", norm)
    parts = [p for p in no_ext.split("/") if p]
    if not parts:
        return None
    leaf = parts[-1]
    if leaf.lower() in ("index", "mod", "main", "__init__") and len(parts) >= 2:
        needle = "/".join(parts[-2:])
    elif len(parts) >= 2 and len(leaf) <= 6:
        needle = "/".join(parts[-2:])
    elif len(parts) >= 3 and parts[-2].lower() not in ("src", "lib", "app", "pkg", "scripts"):
        needle = f"{parts[-2]}/{leaf}"
    else:
        needle = leaf
    return needle if len(needle) >= 4 else None


def compute_blast_radius(paths: list[str], worktree_root: str = ".") -> dict[str, int]:
    """Count distinct source files in `worktree_root` importing/referencing each changed module (zero LLM tokens)."""
    counts: dict[str, int] = {}
    candidates = [p for p in dict.fromkeys(paths) if import_needle_for_path(p)][:25]
    if not candidates:
        return counts

    git_dir = os.path.join(worktree_root, ".git")
    has_git = os.path.exists(git_dir)
    cached_files: list[tuple[str, str]] | None = None

    for p in candidates:
        needle = import_needle_for_path(p)
        if not needle:
            continue
        norm_p = p.replace("\\", "/")
        if has_git:
            try:
                proc = subprocess.run(
                    ["git", "-C", worktree_root, "grep", "-IlF", needle],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                )
                if proc.returncode in (0, 1):
                    hits = [
                        ln.strip()
                        for ln in (proc.stdout or "").splitlines()
                        if ln.strip()
                        and ln.strip().replace("\\", "/") != norm_p
                        and is_production_source_path(ln.strip())
                    ]
                    counts[p] = len(hits)
                    continue
            except Exception:
                pass

        if cached_files is None:
            cached_files = []
            for root, dirs, fnames in os.walk(worktree_root):
                dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "vendor", "dist", ".next")]
                for fn in fnames:
                    rel = os.path.relpath(os.path.join(root, fn), worktree_root).replace("\\", "/")
                    if is_production_source_path(rel):
                        try:
                            with open(os.path.join(root, fn), encoding="utf-8", errors="replace") as fh:
                                cached_files.append((rel, fh.read(120_000)))
                        except OSError:
                            continue
                        if len(cached_files) >= 400:
                            break
                if len(cached_files) >= 400:
                    break
        counts[p] = sum(1 for rel, txt in cached_files if rel != norm_p and needle in txt)
    return counts


def score_file_risk(file_entry: dict, blast_radius: dict[str, int] | None = None) -> int:
    """Score a changed file by domain criticality, reverse-import blast radius, and diff size."""
    path = file_entry.get("path") or ""
    if HIGH_RISK_PATH_RE.search(path):
        base = 100
    elif LOW_RISK_PATH_RE.search(path):
        base = 5
    else:
        base = 40
    deps = min((blast_radius or {}).get(path, 0), 15)
    size_bonus = min(int(file_entry.get("changed_lines") or 0) // 20, 25)
    return base + deps * 8 + size_bonus


def rank_bundles_by_risk(
    bundles: list[list[dict]],
    blast_radius: dict[str, int] | None = None,
) -> list[list[dict]]:
    """Order bundles descending by risk so Bundle 1 (`idx == 0`) always goes to the Lead model."""
    if len(bundles) <= 1:
        return list(bundles)

    def bundle_score(idx_and_bundle: tuple[int, list[dict]]) -> tuple[int, int]:
        orig_idx, b = idx_and_bundle
        scores = [score_file_risk(f, blast_radius) for f in b]
        peak = max(scores) if scores else 0
        total = sum(scores)
        return (-(peak * 10 + total), orig_idx)

    return [b for _, b in sorted(enumerate(bundles), key=bundle_score)]


def infer_model_family(model_id: str) -> str:
    """Map a `provider/model` id to a coarse model family so we can invert same-family review bias."""
    raw = (model_id or "").strip()
    low = raw.lower()
    if not low:
        return ""
    if "claude" in low or "anthropic" in low:
        return "anthropic"
    if any(tag in low for tag in ("gpt", "o1", "o3", "o4", "codex", "openai")):
        return "openai"
    if "gemini" in low or "vertex" in low:
        return "google"
    return raw.split("/")[0].lower() if "/" in raw else ""


def select_worker_candidates(
    bundle_idx: int,
    primary_model: str,
    wingman_model: str,
    fallback_model: str,
    ai_author_family: str = "",
) -> tuple[str, list[str]]:
    """Assign Bundle 0 (highest-risk) across all lenses to `primary_model` (Lead), and sibling bundles to `wingman_model`.

    When the PR was authored by an AI model in the same family as the configured Lead, invert the
    Lead slot so the highest-risk bundle is reviewed by a different family first (self-preference bias).
    """
    clean_wingman = (wingman_model or "").strip()
    author_family = (ai_author_family or "").strip().lower()
    primary_family = infer_model_family(primary_model)
    wingman_family = infer_model_family(clean_wingman)
    is_lead = (bundle_idx == 0) or not clean_wingman or clean_wingman == primary_model
    invert_lead = (
        bool(author_family)
        and bool(clean_wingman)
        and bool(primary_family)
        and primary_family == author_family
        and bool(wingman_family)
        and wingman_family != author_family
    )
    if invert_lead and is_lead:
        inverted = [m for m in dict.fromkeys((clean_wingman, primary_model, fallback_model)) if m]
        return "lead-inverted", inverted
    if is_lead:
        return "lead", [m for m in (primary_model, primary_model, fallback_model) if m]
    return "wingman", [m for m in (clean_wingman, clean_wingman, fallback_model) if m]


def stem_family_key(path: str) -> str:
    """Group implementation, contract, route, and test counterparts under one normalized stem."""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    base = parts[-1] if parts else path
    stem = re.sub(r"\.[a-zA-Z0-9]+$", "", base)
    stem = re.sub(r"\.(?:d|test|spec|stories|gen)$", "", stem, flags=re.I)
    cleaned = COUNTERPART_PREFIX_RE.sub("", stem)
    cleaned = COUNTERPART_SUFFIX_RE.sub("", cleaned).lower()
    if cleaned in GENERIC_FILENAMES or len(cleaned) <= 2:
        for parent in reversed(parts[:-1]):
            p_clean = re.sub(r"^[\[(]|[\])]$", "", parent).lower()
            if p_clean and p_clean not in (
                "src",
                "app",
                "lib",
                "pkg",
                "internal",
                "cmd",
                "api",
                "v1",
                "v2",
                "tests",
                "test",
                "scripts",
            ):
                return p_clean
    return cleaned or base.lower()


def top_dir_key(path: str) -> str:
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    return "/".join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else "")


def split_oversized_file(file_entry: dict, max_lines: int = 1800) -> list[dict]:
    """Split a single file whose diff exceeds `max_lines` across `@@ ` hunk boundaries."""
    if file_entry["changed_lines"] <= max_lines:
        return [file_entry]

    lines = file_entry["annotated"].splitlines()
    header: list[str] = []
    hunks: list[tuple[int, int, list[str]]] = []
    cur_hunk: list[str] = []
    cur_adds = 0
    cur_dels = 0

    for ln in lines:
        if ln.startswith("@@ "):
            if cur_hunk:
                hunks.append((cur_adds, cur_dels, cur_hunk))
            cur_hunk = [ln]
            cur_adds = 0
            cur_dels = 0
        elif not hunks and not cur_hunk:
            header.append(ln)
        else:
            cur_hunk.append(ln)
            if re.match(r"^L\d+\s+\+", ln):
                cur_adds += 1
            elif ln.startswith("       -"):
                cur_dels += 1
    if cur_hunk:
        hunks.append((cur_adds, cur_dels, cur_hunk))

    if len(hunks) <= 1:
        # Single giant hunk: slice body lines into chunks of max_lines
        body = hunks[0][2] if hunks else lines[len(header) :]
        hunk_hdr = [body[0]] if body and body[0].startswith("@@ ") else []
        rest_lines = body[len(hunk_hdr) :]
        slices: list[dict] = []
        step = max(200, max_lines)
        for idx in range(0, len(rest_lines), step):
            seg = rest_lines[idx : idx + step]
            s_adds = sum(1 for x in seg if re.match(r"^L\d+\s+\+", x))
            s_dels = sum(1 for x in seg if x.startswith("       -"))
            slices.append(
                {
                    "path": file_entry["path"],
                    "additions": s_adds,
                    "deletions": s_dels,
                    "changed_lines": max(1, s_adds + s_dels),
                    "annotated": "\n".join(header + hunk_hdr + seg),
                }
            )
        return slices or [file_entry]

    parts_out: list[dict] = []
    acc_hunks: list[str] = []
    acc_adds = 0
    acc_dels = 0
    for h_adds, h_dels, h_lines in hunks:
        h_changed = h_adds + h_dels
        if acc_hunks and (acc_adds + acc_dels + h_changed > max_lines):
            parts_out.append(
                {
                    "path": file_entry["path"],
                    "additions": acc_adds,
                    "deletions": acc_dels,
                    "changed_lines": max(1, acc_adds + acc_dels),
                    "annotated": "\n".join(header + acc_hunks),
                }
            )
            acc_hunks = []
            acc_adds = 0
            acc_dels = 0
        acc_hunks.extend(h_lines)
        acc_adds += h_adds
        acc_dels += h_dels

    if acc_hunks:
        parts_out.append(
            {
                "path": file_entry["path"],
                "additions": acc_adds,
                "deletions": acc_dels,
                "changed_lines": max(1, acc_adds + acc_dels),
                "annotated": "\n".join(header + acc_hunks),
            }
        )
    return parts_out


def bundle_review_files(
    files: list[dict],
    max_files: int = 8,
    max_lines: int = 1100,
) -> list[list[dict]]:
    """Deterministically pack reviewable files (and split oversized single files) into semantic bundles."""
    if not files:
        return []

    expanded: list[dict] = []
    for f in files:
        expanded.extend(split_oversized_file(f, max_lines=max_lines))

    total_lines = sum(f["changed_lines"] for f in expanded)
    if len(expanded) <= max_files and total_lines <= max_lines:
        return [expanded]

    families: dict[str, list[dict]] = {}
    for f in expanded:
        families.setdefault(stem_family_key(f["path"]), []).append(f)

    units: list[tuple[str, str, list[dict]]] = []
    for fkey, members in families.items():
        members_sorted = sorted(members, key=lambda x: x["path"])
        for idx in range(0, len(members_sorted), max_files):
            chunk = members_sorted[idx : idx + max_files]
            units.append((top_dir_key(chunk[0]["path"]), fkey, chunk))

    units.sort(key=lambda u: (u[0], u[1]))

    bundles: list[list[dict]] = []
    cur_bundle: list[dict] = []
    cur_lines = 0

    for _, _, chunk in units:
        chunk_lines = sum(x["changed_lines"] for x in chunk)
        if len(chunk) > 1 and chunk_lines > max_lines:
            for single in chunk:
                s_lines = single["changed_lines"]
                if cur_bundle and (len(cur_bundle) + 1 > max_files or cur_lines + s_lines > max_lines):
                    bundles.append(cur_bundle)
                    cur_bundle = []
                    cur_lines = 0
                cur_bundle.append(single)
                cur_lines += s_lines
            continue

        if cur_bundle and (len(cur_bundle) + len(chunk) > max_files or cur_lines + chunk_lines > max_lines):
            bundles.append(cur_bundle)
            cur_bundle = []
            cur_lines = 0
        cur_bundle.extend(chunk)
        cur_lines += chunk_lines

    if cur_bundle:
        bundles.append(cur_bundle)
    return bundles


def compute_timeout_budget(
    timeout_input: str,
    num_bundles: int,
    total_lines: int,
    max_parallel: int,
) -> tuple[int, int]:
    """Return (total_wall_seconds, per_bundle_attempt_seconds).

    `auto` caps at 50 minutes so a 60-minute GitHub Actions job always has a 10-minute
    reserve for the Judge pass and graceful partial-coverage publishing.
    """
    parallel = max(1, min(max_parallel, max(1, num_bundles)))
    waves = max(1, math.ceil(max(1, num_bundles) / parallel))
    raw = (timeout_input or "auto").strip().lower()
    if raw in ("", "auto"):
        total_min = min(50, max(24, 18 + 5 * waves + total_lines // 800))
    else:
        try:
            total_min = max(5, int(raw))
        except ValueError:
            total_min = 30
    total_sec = total_min * 60
    # Cap each single attempt at <= 14m / 45% of the wave budget so a stalled
    # primary socket can never starve retries and `fallback_model`.
    per_bundle_sec = min(14 * 60, max(4 * 60, int((total_sec / waves) * 0.45)))
    return total_sec, per_bundle_sec


def invoke_pi(
    prompt_text: str,
    model_candidates: list[str],
    thinking: str,
    tools_arg: str,
    rubric_path: str | None,
    attempt_timeout_sec: int,
    deadline_monotonic: float,
    label: str = "review",
    require_verdict: bool = False,
    require_decisions_json: bool = False,
    runner=subprocess.run,
    sleeper=time.sleep,
) -> str | None:
    """Run `pi --print` with prompt piped via stdin and step down thinking/tools after timeouts."""
    active_candidates = [c for c in model_candidates if c]
    saw_timeout = False
    for idx, candidate in enumerate(active_candidates):
        remaining = deadline_monotonic - time.monotonic()
        if remaining < 25:
            sys.stderr.write(f"[{label}] Timeout budget exhausted before attempt {idx + 1}\n")
            break
        has_distinct_fallback = any(c != candidate for c in active_candidates[idx + 1 :])
        reserve_for_fallback = (
            min(300, attempt_timeout_sec + 20)
            if (has_distinct_fallback and remaining > 380)
            else (120 if (has_distinct_fallback and remaining > 200) else 0)
        )
        this_timeout = min(attempt_timeout_sec, max(25, int(remaining - reserve_for_fallback)))

        eff_thinking = thinking
        eff_tools = tools_arg
        eff_prompt = prompt_text
        is_last_attempt = idx + 1 == len(active_candidates)
        if saw_timeout:
            # Previous attempt hit wall-clock timeout: step down thinking (and drop tools on final fallback)
            eff_thinking = "low" if thinking not in ("off", "minimal") else thinking
            if is_last_attempt and tools_arg != "none":
                eff_tools = "none"
                eff_prompt = (
                    prompt_text
                    + "\n\n[Time-budget fallback: tools are disabled for this pass; review directly from `<pr_context>` and the `L<num>` diff above.]"
                )
            elif tools_arg != "none":
                eff_prompt = (
                    prompt_text
                    + "\n\n[Time-budget retry: batch any essential `grep`/`read` lookups into at most 2 fast turns, then emit your final review immediately.]"
                )

        cmd = [
            "pi",
            "--print",
            "--model",
            candidate,
            "--thinking",
            eff_thinking,
        ]
        if eff_tools == "none":
            cmd.append("--no-tools")
        else:
            cmd.extend(["--tools", eff_tools])
        cmd.extend(
            [
                "--no-extensions",
                "--no-mcp",
                "--no-skills",
                "--no-context-files",
                "--no-approve",
                "--no-session",
            ]
        )
        if rubric_path and os.path.isfile(rubric_path) and os.path.getsize(rubric_path) > 0:
            cmd.extend(["--append-system-prompt", rubric_path])

        sys.stdout.write(
            f"[{label}] Running model={candidate} thinking={eff_thinking} tools={eff_tools} timeout={this_timeout}s\n"
        )
        sys.stdout.flush()
        try:
            proc = runner(
                cmd,
                input=eff_prompt,
                text=True,
                capture_output=True,
                timeout=this_timeout,
            )
            out_str = proc.stdout or ""
            if proc.returncode == 0 and out_str.strip():
                if require_verdict and not re.search(r"^\*\*Verdict:\*\*\s*\S+", out_str, re.M):
                    sys.stderr.write(f"[{label}] Attempt on {candidate} omitted **Verdict:** header; retrying\n")
                elif require_decisions_json and not isinstance((extract_json_object(out_str) or {}).get("decisions"), list):
                    sys.stderr.write(f"[{label}] Attempt on {candidate} omitted valid decisions JSON; retrying\n")
                else:
                    return out_str
            else:
                err_preview = (proc.stderr or "").strip()[-400:]
                sys.stderr.write(f"[{label}] Attempt on {candidate} exited {proc.returncode}: {err_preview}\n")
        except subprocess.TimeoutExpired:
            saw_timeout = True
            sys.stderr.write(f"[{label}] Attempt on {candidate} timed out after {this_timeout}s; stepping down\n")
        except Exception as exc:
            sys.stderr.write(f"[{label}] Attempt on {candidate} errored: {exc}\n")

        if idx + 1 < len(active_candidates) and (deadline_monotonic - time.monotonic()) > 40:
            backoff = 4.0 if saw_timeout else (12.0 + random.uniform(0.0, 8.0))
            sleeper(backoff)
    return None


def parse_raw_candidates(raw_md: str, worktree_root: str = ".") -> dict:
    """Extract verdict, effort/security metadata, intro lines, raw findings, and <pr_description>."""
    cleaned, pr_desc = post_review.extract_pr_description(raw_md)
    verdict_m = re.search(r"^\*\*Verdict:\*\*\s*(.+)$", cleaned, re.M)
    verdict = verdict_m.group(1).strip().lower() if verdict_m else "looks good"

    effort_num = 2
    effort_m = re.search(r"\*\*Effort:\*\*\s*(\d)", cleaned)
    if effort_m:
        effort_num = int(effort_m.group(1))
    sec_attn = bool(re.search(r"\*\*Security:\*\*\s*Needs attention", cleaned, re.I))

    candidates: list[dict] = []
    intro_lines: list[str] = []
    after_verdict = False
    cur = None
    in_fence = False

    for ln in cleaned.splitlines():
        if not after_verdict:
            if re.match(r"^\*\*Verdict:\*\*", ln):
                after_verdict = True
            continue
        if re.match(r"^\*\*Effort:\*\*", ln.strip()):
            continue
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
        m = None if in_fence else post_review.HEADER_RE.match(ln)
        if m:
            if cur:
                candidates.append(cur)
            path, start_s, end_s, rest = (
                m.group(1),
                m.group(2),
                m.group(3),
                (m.group(4) or "").strip(),
            )
            s_l = int(start_s)
            e_l = int(end_s) if end_s else s_l
            if e_l < s_l:
                s_l, e_l = e_l, s_l
            cur = {"path": path, "start": s_l, "end": e_l, "rest": rest, "body_lines": []}
        else:
            if cur is not None:
                cur["body_lines"].append(ln)
            elif ln.strip():
                intro_lines.append(ln)
    if cur:
        candidates.append(cur)

    safe_candidates: list[dict] = []
    for c in candidates:
        body_text = "\n".join(c["body_lines"]).strip()
        if not post_review.is_safe_rel_path(worktree_root, c["path"]):
            continue
        if SELF_RETRACTION_RE.search(body_text):
            continue
        c["body_text"] = body_text

        sev = "medium"
        parts = [p.strip() for p in re.split(r"\s*·\s*", c["rest"], maxsplit=1) if p.strip()]
        if parts and parts[0].lower() in SEVERITY_RANK:
            sev = parts[0].lower()
        c["severity"] = sev
        safe_candidates.append(c)

    return {
        "verdict": verdict,
        "effort": effort_num,
        "security_attention": sec_attn,
        "intro_lines": intro_lines,
        "candidates": safe_candidates,
        "pr_description": pr_desc,
    }


def extract_json_object(text: str) -> dict | None:
    """Extract the first valid JSON object (preferring one with a `decisions` list) using `raw_decode`."""
    if not text:
        return None
    decoder = json.JSONDecoder()
    first_dict: dict | None = None
    pos = 0
    while True:
        brace = text.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end_pos = decoder.raw_decode(text, brace)
            if isinstance(obj, dict):
                if isinstance(obj.get("decisions"), list):
                    return obj
                if first_dict is None:
                    first_dict = obj
            pos = max(brace + 1, end_pos)
        except ValueError:
            pos = brace + 1
    return first_dict


DEEP_LOGIC_LENS = (
    "\n\n### Specialist Lens: Functional Correctness, Callers & State Integrity\n"
    "Focus this pass strictly on broken callers/contracts across the repo, concrete boundary/null/empty inputs, "
    "concurrency/race conditions, partial state writes, resource leaks, and missing test updates."
)
DEEP_SECURITY_LENS = (
    "\n\n### Specialist Lens: Security, Trust Boundaries & Repository Rules\n"
    "Focus this pass strictly on missing auth/tenant/permission checks, injection/path-traversal/SSRF, "
    "secret/PII leaks, schema-vs-guard drift, swallowed errors, and explicit `AGENTS.md`/`CLAUDE.md` rules."
)


def demote_rest_to_low(rest: str) -> str:
    parts = [p.strip() for p in re.split(r"\s*·\s*", rest or "", maxsplit=1) if p.strip()]
    if len(parts) == 2 and parts[0].lower() in ("high", "medium", "low"):
        return f"Low · {parts[1]}"
    return f"Low · {rest}" if rest else "Low · Minor issue"


def _candidate_confidence(cand: dict) -> int:
    """Read a candidate's Judge confidence for ranking (missing/invalid falls back to `80`).

    `_rank_confidence` holds the synthetic `70` used to rank candidates the Judge never decided on, so it
    is read here (ranking only) and never reported as a real Judge confidence in `--json-out`.
    """
    raw = cand.get("confidence")
    if raw is None:
        raw = cand.get("_rank_confidence")
    if raw is None:
        return 80
    if isinstance(raw, bool):
        return 80
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return 80


def _optional_confidence(cand: dict) -> int | None:
    """Emit the real Judge confidence for `--json-out`, or `None` when the candidate was never verified."""
    raw = cand.get("confidence")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def parse_validated_judge_decisions(
    decisions_obj: dict | None, num_candidates: int
) -> dict[int, tuple[str, int]]:
    """Single source of truth for Judge rows: strict validation, no fabricated verdicts, no index conflicts.

    A row is accepted only when it carries an in-range integer `index`, an explicit `action` string, and a
    finite numeric `confidence` inside `0..100`. Missing `action` is NOT defaulted to `keep` and a missing or
    malformed `confidence` is NOT defaulted to `65`: such rows are skipped so the candidate stays *undecided*
    (reported as partial coverage) instead of being silently kept with an invented precision score.
    Conflicting duplicate rows for the same index leave that index undecided regardless of row order.
    """
    if not decisions_obj or not isinstance(decisions_obj.get("decisions"), list):
        return {}
    valid_by_idx: dict[int, tuple[str, int]] = {}
    conflicted: set[int] = set()
    for item in decisions_obj["decisions"]:
        if not isinstance(item, dict):
            continue
        idx = item.get("index")
        if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < num_candidates:
            continue
        raw_act = item.get("action")
        if not isinstance(raw_act, str):
            continue
        act = raw_act.strip().lower()
        if act not in ("keep", "drop", "disarm_suggestion"):
            continue
        raw_conf = item.get("confidence")
        if raw_conf is None or isinstance(raw_conf, bool):
            continue
        if isinstance(raw_conf, int):
            # Fast path with NO `float()` call: `float(10**500)` raises `OverflowError`, so a single
            # oversized Judge row must be range-checked as an int and skipped, never crash the parse.
            if not 0 <= raw_conf <= 100:
                continue
            conf = raw_conf
        else:
            try:
                val = float(raw_conf)
            except (TypeError, ValueError, OverflowError):
                # `OverflowError` = a 500-digit int/float string; skip only that row.
                continue
            if not math.isfinite(val) or not 0.0 <= val <= 100.0:
                continue
            conf = int(val)
        if idx in conflicted:
            continue
        if idx in valid_by_idx and valid_by_idx[idx] != (act, conf):
            # Two rows disagree about the same candidate: keep neither, so it stays undecided.
            valid_by_idx.pop(idx)
            conflicted.add(idx)
            continue
        valid_by_idx[idx] = (act, conf)
    return valid_by_idx


def apply_judge_decisions(candidates: list[dict], decisions_obj: dict | None) -> list[dict]:
    """Filter, confidence-gate (`>=80` inline, `65..79` demoted to Low), and disarm candidates."""
    if not decisions_obj or not isinstance(decisions_obj.get("decisions"), list):
        return candidates

    decision_by_idx = parse_validated_judge_decisions(decisions_obj, len(candidates))

    kept: list[dict] = []
    for i, c in enumerate(candidates):
        if i not in decision_by_idx:
            # Missing decision from partial Judge output: demote to Low so unverified items never land inline
            # under chill. `confidence` stays absent (reported as `null`) so no fabricated Judge verdict is
            # published; `_rank_confidence` only feeds deterministic ordering.
            updated = dict(c)
            updated["severity"] = "low"
            updated.pop("confidence", None)
            updated["_rank_confidence"] = 70
            updated["rest"] = demote_rest_to_low(updated.get("rest") or "")
            kept.append(updated)
            continue
        act, conf = decision_by_idx[i]
        sev = (c.get("severity") or "medium").lower()
        if act == "drop" or conf < 65:
            sys.stdout.write(f"[judge] Dropped candidate [{i}] {c['path']}:{c['start']}-{c['end']} (conf={conf})\n")
            continue
        updated = dict(c)
        updated["confidence"] = conf
        if conf < 80 and sev in ("high", "medium"):
            updated["severity"] = "low"
            updated["rest"] = demote_rest_to_low(updated.get("rest") or "")
            sys.stdout.write(
                f"[judge] Demoted candidate [{i}] {c['path']}:{c['start']}-{c['end']} to Low (conf={conf})\n"
            )
        if act == "disarm_suggestion":
            updated["body_text"] = post_review.disarm_suggestion(updated["body_text"])
        kept.append(updated)
    return kept


def extract_resolved_threads_summary(gql_data: dict) -> list[str]:
    pr = (((gql_data.get("data") or {}).get("repository") or {}).get("pullRequest")) or {}
    threads = ((pr.get("reviewThreads") or {}).get("nodes")) or []
    out: list[str] = []
    for t in threads:
        if not t or not t.get("isResolved"):
            continue
        c_nodes = ((t.get("comments") or {}).get("nodes")) or []
        if not c_nodes:
            continue
        path = t.get("path") or "unknown"
        ln = t.get("line") or t.get("originalLine") or "?"
        summary = fetch_pr_context.clean_body(c_nodes[0].get("body") or "", limit=300)
        # Deliberately NEUTRAL: GitHub's `isOutdated == False` does NOT mean the thread was dismissed —
        # the fix may have landed in a caller file that this thread never touched (same reason
        # `fetch_pr_context` never treats a bare acknowledgment as pushback). Explicit pushback is
        # already carried by `extract_downvoted_feedback` (`👎`) and `team_learnings`, so labeling the
        # thread here would only invite the Judge to re-nag a fixed issue.
        out.append(f"- `{path}:{ln}` [RESOLVED]: {summary}")
    return out[-15:]


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def extract_enclosing_excerpt(
    flines: list[str], start: int, end: int, max_lines: int = 72
) -> tuple[int, int]:
    """Widen `[start, end]` to the enclosing function/class so the Judge sees guards, types, and cleanup."""
    total = len(flines)
    if total <= 0:
        return 1, 0
    start = max(1, min(int(start), total))
    end = max(start, min(int(end), total))
    start_indent = _line_indent(flines[start - 1])

    lo = max(1, start - 14)
    floor = max(1, start - 45)
    for ln_no in range(start, floor - 1, -1):
        text = flines[ln_no - 1]
        stripped = text.strip()
        if not stripped:
            continue
        is_decl = bool(SCOPE_HEADER_RE.match(stripped))
        is_lower_scope = _line_indent(text) < start_indent and (
            bool(SCOPE_HEADER_RE.match(stripped))
            or stripped.endswith("{")
            or stripped.endswith(":")
            or stripped == ")"
        )
        if is_decl or is_lower_scope:
            lo = ln_no
            break

    hi = min(total, end + 20)
    span = end - start + 1
    budget = max(int(max_lines), span)
    # Trim the larger slack first so `[start, end]` always stays fully visible.
    while (hi - lo + 1) > budget:
        room_above = start - lo
        room_below = hi - end
        if room_above >= room_below and room_above > 0:
            lo += 1
        elif room_below > 0:
            hi -= 1
        else:
            break
    return lo, hi


JUDGE_THINKING_FLOOR = ("off", "minimal", "low")

# Hard per-candidate budget for the ground-truth excerpt embedded in the Judge prompt. A Finder that cites a
# whole 400-line file (or a minified single-line bundle) must never be able to blow up the prompt.
JUDGE_EXCERPT_MAX_LINES = 72
JUDGE_EXCERPT_MAX_CHARS = 6000
JUDGE_EXCERPT_EDGE_LINES = 32
JUDGE_EXCERPT_LINE_CHARS = 240


def _clamp_excerpt_line(text: str, limit: int = JUDGE_EXCERPT_LINE_CHARS) -> str:
    """Clamp one rendered excerpt line so a minified/generated line cannot dominate the prompt."""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _render_excerpt_line(flines: list[str], ln_no: int, marker: str) -> str:
    """Render one excerpt line (`>>` cited, two-space context) under the per-line character clamp."""
    return _clamp_excerpt_line(f"{marker} L{ln_no:<5d} {flines[ln_no - 1]}")


def _omission_marker(omitted_count: int, path: str) -> str:
    """Tell the Judge how to inspect a hidden middle instead of guessing what it contains."""
    return f"  ... [{omitted_count} lines omitted — use read({path!r}, offset=..., limit=...) to inspect] ..."


def render_judge_excerpt(flines: list[str], start: int, end: int, path: str) -> str:
    """Render one candidate's ground-truth excerpt inside a hard line and character budget.

    A range that fits `JUDGE_EXCERPT_MAX_LINES` keeps the full enclosing function/class context (guards,
    types, cleanup) via `extract_enclosing_excerpt`. A range that is itself wider than that budget is NOT
    grown — the head and tail are shown around an explicit omission marker that tells the Judge how to
    inspect the middle with `read(...)`. Individual lines are clamped to `JUDGE_EXCERPT_LINE_CHARS` and the
    joined block is capped at `JUDGE_EXCERPT_MAX_CHARS`.
    """
    total = len(flines)
    if total <= 0:
        return ""
    start = max(1, min(int(start), total))
    end = max(start, min(int(end), total))
    if end - start + 1 <= JUDGE_EXCERPT_MAX_LINES:
        lo, hi = extract_enclosing_excerpt(flines, start, end, max_lines=JUDGE_EXCERPT_MAX_LINES)
        lead_lines = [_render_excerpt_line(flines, ln, "  ") for ln in range(lo, start)]
        cited_lines = [_render_excerpt_line(flines, ln, ">>") for ln in range(start, end + 1)]
        trail_lines = [_render_excerpt_line(flines, ln, "  ") for ln in range(end + 1, hi + 1)]
        # Enclosing context is expendable, the cited lines are not: trim the longer slack side first so a
        # narrow citation inside a wide enclosing block can never push the cited lines out of the prompt.
        while (lead_lines or trail_lines) and (
            len("\n".join([*lead_lines, *cited_lines, *trail_lines])) > JUDGE_EXCERPT_MAX_CHARS
        ):
            if trail_lines and (not lead_lines or len(trail_lines) >= len(lead_lines)):
                trail_lines.pop()
            else:
                lead_lines.pop(0)
        block = "\n".join([*lead_lines, *cited_lines, *trail_lines])
        if len(block) <= JUDGE_EXCERPT_MAX_CHARS:
            return block
        # The cited range ALONE busts the character budget: fall through to the head+marker+tail allocator
        # below so both `L<start>` and `L<end>` survive instead of losing the tail of the citation.
    return _render_budgeted_judge_excerpt(flines, start, end, path)


def _render_budgeted_judge_excerpt(flines: list[str], start: int, end: int, path: str) -> str:
    """Show the head and tail of `[start, end]` inside `JUDGE_EXCERPT_MAX_CHARS`, both edges intact.

    A wide (or char-heavy) range cannot be shown whole, so its budget is split evenly between a head pool
    starting at `start` and a tail pool ending at `end`, with an explicit omission marker describing the
    gap. Clamped lines are at most `JUDGE_EXCERPT_LINE_CHARS + 11` chars, so even a file of nothing but
    240-char lines keeps `L<start>`, `L<end>`, and the marker inside `JUDGE_EXCERPT_MAX_CHARS`.
    """
    span = end - start + 1
    if span <= 1:
        head_end, tail_start = start, end + 1
    else:
        head_end = min(end - 1, start + JUDGE_EXCERPT_EDGE_LINES - 1)
        tail_start = max(head_end + 1, end - JUDGE_EXCERPT_EDGE_LINES + 1)
    head_pool = [(ln, _render_excerpt_line(flines, ln, ">>")) for ln in range(start, head_end + 1)]
    tail_pool = [(ln, _render_excerpt_line(flines, ln, ">>")) for ln in range(tail_start, end + 1)]

    def _assemble(kept_head: list[tuple[int, str]], kept_tail: list[tuple[int, str]]) -> str:
        head_line = kept_head[-1][0] if kept_head else start - 1
        tail_line = kept_tail[0][0] if kept_tail else end + 1
        omitted_count = max(0, tail_line - head_line - 1)
        parts = [text for _, text in kept_head]
        if omitted_count > 0:
            parts.append(_omission_marker(omitted_count, path))
        parts.extend(text for _, text in kept_tail)
        return "\n".join(parts)

    if tail_start <= head_end + 1:
        # The pools cover `[start, end]` with no gap: ship the whole thing when it fits, marker-free.
        joined = _assemble(head_pool, tail_pool)
        if len(joined) <= JUDGE_EXCERPT_MAX_CHARS:
            return joined

    # Reserve the worst-case marker (largest omitted count = most digits) plus its two line breaks.
    avail = max(0, JUDGE_EXCERPT_MAX_CHARS - len(_omission_marker(max(0, end - start - 1), path)) - 2)
    half = avail // 2

    kept_head: list[tuple[int, str]] = []
    head_used = 0
    h = 0
    while h < len(head_pool):
        cost = len(head_pool[h][1]) + (1 if kept_head else 0)
        if kept_head and head_used + cost > half:
            break
        kept_head.append(head_pool[h])
        head_used += cost
        h += 1

    kept_tail_rev: list[tuple[int, str]] = []
    tail_used = 0
    t = len(tail_pool) - 1
    tail_limit = max(0, avail - head_used)
    while t >= 0:
        cost = len(tail_pool[t][1]) + (1 if kept_tail_rev else 0)
        if kept_tail_rev and tail_used + cost > tail_limit:
            break
        kept_tail_rev.append(tail_pool[t])
        tail_used += cost
        t -= 1

    # Hand unused slack back to the other side so a one-sided pool never wastes half the budget.
    slack = avail - head_used - tail_used
    while slack > 0 and h < len(head_pool):
        cost = len(head_pool[h][1]) + (1 if kept_head else 0)
        if cost > slack:
            break
        kept_head.append(head_pool[h])
        head_used += cost
        slack -= cost
        h += 1
    while slack > 0 and t >= 0:
        cost = len(tail_pool[t][1]) + (1 if kept_tail_rev else 0)
        if cost > slack:
            break
        kept_tail_rev.append(tail_pool[t])
        tail_used += cost
        slack -= cost
        t -= 1

    kept_tail = list(reversed(kept_tail_rev))
    block = _assemble(kept_head, kept_tail)
    # Defensive only: never drop `L<start>` or `L<end>`, and recompute the omitted count as we trim.
    while len(block) > JUDGE_EXCERPT_MAX_CHARS and (len(kept_head) > 1 or len(kept_tail) > 1):
        if len(kept_head) >= len(kept_tail) and len(kept_head) > 1:
            kept_head.pop()
        elif len(kept_tail) > 1:
            kept_tail.pop(0)
        else:
            break
        block = _assemble(kept_head, kept_tail)
    return block


def judge_thinking_level(thinking: str, security_attention: bool, candidates: list[dict]) -> str:
    """Escalate the Judge to `medium` thinking only when a High finding or security signal is in play."""
    high_stakes = bool(security_attention) or any(
        (c.get("severity") or "").lower() == "high" for c in candidates
    )
    base = (thinking or "").strip().lower()
    return "medium" if high_stakes and base not in JUDGE_THINKING_FLOOR else "low"


def build_judge_input(
    candidates: list[dict],
    judge_prompt: str,
    gql_data: dict | None = None,
    scoped_rules_md: str = "",
    worktree_root: str = ".",
    team_learnings: str = "",
) -> str:
    blocks = [judge_prompt.strip()]
    if scoped_rules_md.strip():
        blocks.extend(["", "## Path-Scoped Repository Rules (from `base` branch)", "", scoped_rules_md.strip()])
    if team_learnings.strip():
        blocks.extend(
            [
                "",
                "## Team Review Learnings & Past Pushback (Living Memory)",
                "Drop non-critical / preference repeats that conflict with prior maintainer pushback below (never suppress concrete High/Medium runtime bugs or security flaws):",
                "",
                team_learnings.strip(),
            ]
        )
    resolved_summary = extract_resolved_threads_summary(gql_data or {})
    if resolved_summary:
        blocks.extend(["", "## Previously Resolved Threads on This PR", "", *resolved_summary])
    downvoted_summary = fetch_pr_context.extract_downvoted_feedback(gql_data or {})
    if downvoted_summary:
        blocks.extend(
            [
                "",
                "## Downvoted Minor Suggestions on This PR (Suppress Low/Nitpick Repeats Only)",
                "Drop non-critical / `Low` preference repeats of these items; NEVER suppress a concrete `High`/`Medium` bug, broken caller, or security defect:",
                "",
                *downvoted_summary,
            ]
        )
    blocks.extend(["", "## Candidate Findings to Verify", ""])
    for i, c in enumerate(candidates):
        loc = f"{c['path']}:{c['start']}-{c['end']}" if c["start"] != c["end"] else f"{c['path']}:{c['start']}"
        full_path = post_review.safe_worktree_file(worktree_root, c["path"])
        if full_path:
            with open(full_path, encoding="utf-8", errors="replace") as ffh:
                flines = ffh.read().splitlines()
            excerpt_block = render_judge_excerpt(flines, c["start"], c["end"], c["path"])
        else:
            excerpt_block = "(path not present inside repository worktree)"

        blocks.extend(
            [
                f"### Candidate [{i}] — `{loc}` · {c['rest']}",
                c["body_text"],
                "",
                f"Ground-truth file excerpt (`{c['path']}`):",
                "```",
                excerpt_block,
                "```",
                "",
            ]
        )
    return "\n".join(blocks)


def rank_candidates(candidates: list[dict], max_findings: int = 8) -> list[dict]:
    """Severity first, then higher verified confidence, then original finder order."""
    ranked = sorted(
        enumerate(candidates),
        key=lambda pair: (
            SEVERITY_RANK.get(pair[1].get("severity", "medium"), 1),
            -_candidate_confidence(pair[1]),
            pair[0],
        ),
    )
    return [c for _, c in ranked[:max_findings]]


def compute_verdict(
    selected: list[dict],
    security_attention: bool,
    has_partial_failure: bool = False,
) -> tuple[str, str]:
    if not selected:
        verdict = "incomplete (partial coverage)" if has_partial_failure else "looks good"
        return verdict, "No issues"
    verdict = (
        "needs changes" if any(c.get("severity") in ("high", "medium") for c in selected) else "nits"
    )
    return verdict, ("Needs attention" if security_attention else "No issues")


def assemble_review_markdown(
    candidates: list[dict],
    effort: int,
    security_attention: bool,
    extra_notes: list[str],
    pr_description: str | None,
    max_findings: int = 8,
    has_partial_failure: bool = False,
) -> str:
    selected = rank_candidates(candidates, max_findings=max_findings)
    verdict, sec_str = compute_verdict(selected, security_attention, has_partial_failure)

    out = [
        "## Review by Huggy",
        "",
        f"**Verdict:** {verdict}",
        f"**Effort:** {max(1, min(5, effort))} · **Security:** {sec_str}",
    ]
    if extra_notes:
        out.extend(["", "\n".join(extra_notes)])
    elif not selected:
        out.extend(["", "No actionable defects found in this change."])

    for c in selected:
        loc = f"{c['path']}:{c['start']}-{c['end']}" if c["start"] != c["end"] else f"{c['path']}:{c['start']}"
        heading = f"### `{loc}`" + (f" · {c['rest']}" if c["rest"] else "")
        out.extend(["", heading, "", c["body_text"]])

    if pr_description:
        out.extend(["", "<pr_description>", pr_description.strip(), "</pr_description>"])

    return "\n".join(out).strip() + "\n"


def redact_secret(text: str, secret: str) -> str:
    out = text
    api_env = os.environ.get("PI_API_KEY_ENV") or "OPENCODE_API_KEY"
    for candidate in (
        secret,
        os.environ.get(api_env) or "",
        os.environ.get("GOOGLE_CLOUD_API_KEY") or "",
    ):
        if candidate:
            out = out.replace(candidate, "[redacted]")
    gcp_json = os.environ.get("PI_GCP_CREDENTIALS_JSON") or ""
    if gcp_json:
        out = out.replace(gcp_json, "[redacted]")
        try:
            pk = (json.loads(gcp_json) or {}).get("private_key") or ""
            if pk:
                out = out.replace(pk, "[redacted]").replace(pk.replace("\n", "\\n"), "[redacted]")
        except ValueError:
            pass
    return out


def strip_pr_description_section(template_text: str) -> str:
    """Remove only the `<pr_description>` instruction block while preserving trailing extra_instructions."""
    return re.sub(
        r"\n*Finally, check the `Current PR Description`.*?</pr_description>\s*",
        "\n\n",
        template_text,
        flags=re.S,
    ).strip()


def scrubbed_static_env(isolated_dir: str | None = None) -> dict[str, str]:
    """Return the ONLY environment a local static/syntax subprocess may inherit (no secrets, ever).

    Callers pass a fresh throwaway directory as `isolated_dir`; `HOME`, `TMPDIR`, and every tool cache
    then point inside it so no credential file from the runner (`$RUNNER_TEMP/pi-gcp-sa-*.json`,
    `$HOME/.config/gcloud`) is reachable, and bytecode is never written into the PR worktree.
    """
    env = {k: os.environ[k] for k in STATIC_HINT_ENV_KEYS if k in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if isolated_dir:
        env["HOME"] = isolated_dir
        env["TMPDIR"] = isolated_dir
        env["XDG_CACHE_HOME"] = isolated_dir
        env["RUFF_CACHE_DIR"] = isolated_dir
    return env


def _diag_path_to_rel(path: str, worktree_root: str, rel_by_abs: dict[str, str] | None = None) -> str:
    """Map a tool diagnostic path (absolute `/...` or relative) back to a changed-file `rel`."""
    norm = (path or "").replace("\\", "/").strip()
    if not norm:
        return ""
    candidate = norm if os.path.isabs(norm) else os.path.join(worktree_root, norm)
    try:
        canonical = os.path.realpath(candidate)
    except (OSError, ValueError):
        return ""
    if rel_by_abs and canonical in rel_by_abs:
        return rel_by_abs[canonical]
    return _relative_diag_path(norm, worktree_root)


def _relative_diag_path(path: str, worktree_root: str) -> str:
    norm = (path or "").replace("\\", "/").strip()
    if not norm:
        return ""
    if os.path.isabs(norm):
        try:
            norm = os.path.relpath(os.path.realpath(norm), os.path.realpath(worktree_root))
        except (OSError, ValueError):
            return ""
    norm = norm.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return "" if norm.startswith("../") else norm


KNOWN_PATH_REST_RE = re.compile(r"^:(?P<line>\d+)(?::\d+)?\s*(?::\s*|\s+)(?P<msg>.+)$")


def _parse_static_diagnostics(
    raw: str, known_paths: tuple[str, ...] = ()
) -> list[tuple[str, int, str]]:
    """Parse `path:line[:col]: message`, ruff concise, actionlint/shellcheck gcc, and py_compile output."""
    diags: list[tuple[str, int, str]] = []
    lines = (raw or "").splitlines()
    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue
        py_m = PYCOMPILE_FILE_RE.search(line)
        if py_m:
            msg = "syntax error"
            for follow in lines[idx + 1 : idx + 8]:
                if ERROR_LINE_RE.match(follow.strip()):
                    msg = follow.strip()
                    break
            diags.append((py_m.group("path"), int(py_m.group("line")), msg))
            continue
        probe = line[2:] if line.startswith("./") else line
        matched_known = False
        for kp in known_paths:
            if kp and probe.startswith(f"{kp}:"):
                rest_m = KNOWN_PATH_REST_RE.match(probe[len(kp) :])
                if rest_m:
                    msg = (rest_m.group("msg") or "").strip()
                    if msg and not msg.startswith("//"):
                        diags.append((kp, int(rest_m.group("line")), msg))
                    matched_known = True
                    break
        if matched_known:
            continue
        m = DIAG_LINE_RE.match(line)
        if not m:
            continue
        msg = (m.group("msg") or "").strip()
        if not msg or msg.startswith("//"):
            continue
        diags.append((m.group("path"), int(m.group("line")), msg))
    return diags


def _has_live_credentials_in_env(env: dict | None = None) -> bool:
    """True when the process environment still holds a live credential that a child process could read.

    External lint subprocesses inherit `/proc/$PPID/environ`, so a PR-controlled lint command must never
    run from a process that has `PI_API_KEY`, `PI_GCP_CREDENTIALS_JSON`, or any VCS/model token in scope.
    """
    source = os.environ if env is None else env
    keys = list(CREDENTIAL_ENV_KEYS)
    api_key_env = (source.get("PI_API_KEY_ENV") or "").strip()
    if api_key_env:
        keys.append(api_key_env)
    for key in dict.fromkeys(keys):
        if (source.get(key) or "").strip():
            return True
    return False


def _unprivileged_user_available(worktree_root: str, runner, safe_env: dict[str, str]) -> bool:
    """True when `sudo -n -u nobody` can read the worktree, so a custom lint command can be sandboxed.

    A `False` result means `collect_diff_static_hints` skips `custom_lint_cmd` entirely and logs a diagnostic:
    it never falls back to running the PR-controlled command as `runner` (which would expose the live model
    and cloud credentials this process holds). Only a real `subprocess.run` is probed, so test doubles
    deterministically report the sandbox as unavailable instead of depending on host sudoers configuration.
    """
    if runner is not subprocess.run or os.name != "posix" or not shutil.which("sudo"):
        return False
    try:
        probe = runner(
            ["sudo", "-n", "-u", "nobody", "test", "-r", os.path.abspath(worktree_root)],
            capture_output=True,
            timeout=3,
            env=safe_env,
        )
    except Exception:
        return False
    return getattr(probe, "returncode", 1) == 0


def collect_diff_static_hints(
    diff_text: str,
    changed_paths: list[str],
    worktree_root: str = ".",
    custom_lint_cmd: str = "",
    runner=subprocess.run,
) -> str:
    """Run secret-free, read-only local syntax/lint probes and keep ONLY PR-diff-adjacent diagnostics.

    Zero LLM tokens and zero third-party Python deps. Python syntax is validated in-process with
    `compile(..., "exec", dont_inherit=True)` (it parses and byte-compiles in memory but executes no Python
    code, imports nothing from the PR tree, ignores `sys.path`/`py_compile.py`/`sitecustomize.py`/`.pth`,
    and writes no `.pyc`). External probes use a strictly scrubbed environment (`PATH`, `LANG`, `LC_ALL` only;
    `HOME`/`TMPDIR`/caches redirected into a throwaway directory) and are refused entirely while the parent
    still holds live credentials.

    A custom `custom_lint_cmd` is PR-controlled shell, so it runs **only** inside the unprivileged `nobody`
    sandbox; when that sandbox is unavailable on the host the command is skipped with a diagnostic instead of
    falling back to the credential-holding `runner` user (where `/proc/<ppid>/environ` and `$HOME` state would
    expose custom-named caller secrets). Trusted runner binaries (`ruff --isolated`, `actionlint`,
    `shellcheck`) and the in-process compiler do not execute PR code and keep running when it is empty.
    Every probed path is resolved through `post_review.safe_worktree_file`, so symlink escapes are dropped
    and the canonical absolute `/...` argument can never be parsed as a command-line flag.
    """
    changed = [p for p in dict.fromkeys(changed_paths or []) if p]
    if not changed:
        return ""

    on_disk: dict[str, str] = {}
    for rel in changed:
        full = post_review.safe_worktree_file(worktree_root, rel)
        if full:
            on_disk[rel] = full
    if not on_disk:
        return ""
    rel_by_abs = {path: rel for rel, path in on_disk.items()}

    adjacent: dict[str, set[int]] = {}
    try:
        hunk_of = post_review.parse_diff_hunks(diff_text or "")
    except Exception as exc:
        sys.stderr.write(f"[static-hints] could not parse diff hunks: {exc}\n")
        hunk_of = {}
    for path, line in hunk_of:
        if path not in on_disk:
            continue
        bucket = adjacent.setdefault(path, set())
        for delta in range(-STATIC_HINT_ADJACENT_LINES, STATIC_HINT_ADJACENT_LINES + 1):
            bucket.add(line + delta)
    if not adjacent:
        return ""

    safe_env: dict[str, str] = {}
    raw_chunks: list[str] = []
    # Structured in-process diagnostics keep `path:line` verbatim, so a filename containing spaces
    # (`src/bad name.py`) is never re-parsed out of free-form tool output.
    structured_diags: list[tuple[str, int, str]] = []

    def _run(cmd: list[str], timeout: int) -> None:
        try:
            proc = runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=safe_env,
                cwd=worktree_root,
            )
        except Exception as exc:
            sys.stderr.write(f"[static-hints] {cmd[0]} skipped: {exc}\n")
            return
        if getattr(proc, "returncode", 0) not in (0, 1):
            sys.stderr.write(f"[static-hints] {cmd[0]} exited {proc.returncode}; hints may be incomplete\n")
        raw_chunks.append((proc.stdout or "") + "\n" + (proc.stderr or ""))

    py_files = sorted(p for p in on_disk if p.endswith(".py"))
    wf_files = sorted(
        p for p in on_disk if p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml"))
    )
    sh_files = sorted(p for p in on_disk if p.endswith(".sh"))
    py_abs = [on_disk[p] for p in py_files]
    wf_abs = [on_disk[p] for p in wf_files]
    sh_abs = [on_disk[p] for p in sh_files]

    # In-process `compile()`: parses AND byte-compiles in memory (catching compile-time-only errors such as
    # `return` outside a function, which `ast.parse` accepts) while never executing PR code and never writing
    # bytecode, so it is the one probe that is always safe to run from the credential-holding review process.
    for rel in py_files:
        abs_path = on_disk[rel]
        try:
            with open(abs_path, "rb") as pfh:
                raw_bytes = pfh.read(STATIC_HINT_MAX_PY_BYTES + 1)
        except OSError:
            continue
        if len(raw_bytes) > STATIC_HINT_MAX_PY_BYTES:
            continue
        try:
            compile(raw_bytes, rel, "exec", dont_inherit=True)
        except SyntaxError as exc:
            structured_diags.append((rel, exc.lineno or 1, f"SyntaxError: {exc.msg}"))
        except (ValueError, MemoryError, RecursionError):
            continue

    # Refuse every external probe while credentials are live: a child would inherit them.
    if _has_live_credentials_in_env():
        sys.stderr.write(
            "[static-hints] Skipping external lint subprocesses while credentials are present in parent "
            "environment; run `--collect-hints` in a credential-free step.\n"
        )
    else:
        # A fresh throwaway HOME/TMPDIR/cache under `/tmp` keeps credentials and bytecode away from the
        # runner and stays world-traversable when privileges drop to `nobody`.
        base_tmp = "/tmp" if os.path.isdir("/tmp") else None
        isolated_dir = tempfile.mkdtemp(prefix="huggy-lint-", dir=base_tmp)
        ran_as_nobody = False
        try:
            safe_env.update(scrubbed_static_env(isolated_dir))

            lint_cmd = (custom_lint_cmd or "").strip()
            if lint_cmd:
                if _unprivileged_user_available(worktree_root, runner, safe_env):
                    # Drop to `nobody` and re-apply `safe_env` past `sudo`'s `env_reset`/`secure_path`.
                    ran_as_nobody = True
                    try:
                        os.chmod(isolated_dir, 0o1777)
                    except OSError:
                        pass
                    env_kv = [f"{k}={v}" for k, v in sorted(safe_env.items())]
                    _run(["sudo", "-n", "-u", "nobody", "--", "env", *env_kv, "bash", "-c", lint_cmd], 20)
                else:
                    # Never fall back to the `runner` user: this process holds model/cloud credentials and
                    # `$HOME` state, both readable from a custom-named PR-controlled command.
                    sys.stderr.write(
                        "[static-hints] Skipping custom review_lint_cmd: unprivileged 'nobody' sandbox is "
                        "unavailable on this host.\n"
                    )
            else:
                # `--isolated`: auto-detected ruff never loads untrusted PR config files.
                if py_abs and shutil.which("ruff", path=safe_env.get("PATH")):
                    _run(["ruff", "check", "--isolated", "--output-format", "concise", "--", *py_abs], 20)
                if wf_abs and shutil.which("actionlint", path=safe_env.get("PATH")):
                    # Go's `flag` package honours `--`; keep it so argument handling stays unambiguous.
                    _run(["actionlint", "--", *wf_abs], 20)
                if sh_abs and shutil.which("shellcheck", path=safe_env.get("PATH")):
                    # ShellCheck's option parser has no portable `--` terminator, so the guarantee here is that
                    # every argument is a canonical `/...` path and therefore can never look like a flag.
                    _run(["shellcheck", "-f", "gcc", *sh_abs], 20)
        finally:
            nobody_cleanup_detail = ""
            if ran_as_nobody:
                try:
                    proc = runner(
                        ["sudo", "-n", "-u", "nobody", "--", "rm", "-rf", isolated_dir],
                        capture_output=True,
                        timeout=5,
                        env=safe_env,
                    )
                    if getattr(proc, "returncode", 0) != 0:
                        # EXPECTED under sticky `/tmp`: `nobody` empties the directory, then the trailing
                        # `rmdir` fails on the `runner`-owned parent. Hold the detail instead of warning
                        # now — the residual check below is the only thing that knows whether it survived.
                        nobody_cleanup_detail = f" (nobody cleanup returned {proc.returncode})"
                except Exception as exc:
                    nobody_cleanup_detail = f" ({exc})"
            # Residual check: `nobody`-owned files can survive the unprivileged rm, so never assume success.
            shutil.rmtree(isolated_dir, ignore_errors=True)
            if os.path.exists(isolated_dir):
                sys.stderr.write(
                    f"[static-hints] warning: temporary lint dir {isolated_dir} could not be removed"
                    f"{nobody_cleanup_detail}\n"
                )

    # Single pass over BOTH budgets: an oversized diagnostic is skipped without consuming a line slot,
    # so twelve oversized hints can never block a shorter thirteenth that still fits the char budget.
    seen: set[tuple[str, int, str]] = set()
    out_lines: list[str] = []
    used = 0
    known_diag_paths = tuple(
        sorted(set(on_disk.keys()) | set(rel_by_abs.keys()), key=len, reverse=True)
    )
    all_diags = [
        *structured_diags,
        *(diag for raw in raw_chunks for diag in _parse_static_diagnostics(raw, known_diag_paths)),
    ]
    for raw_path, line_no, msg in all_diags:
        rel = _diag_path_to_rel(raw_path, worktree_root, rel_by_abs)
        if rel not in on_disk or line_no not in adjacent.get(rel, ()):
            continue
        key = (rel, line_no, msg)
        if key in seen:
            continue
        seen.add(key)
        hint = f"- `{rel}:{line_no}` {msg}"
        # Whole-hint budget: never publish a truncated, misleading `path:line`, so skip the oversized
        # diagnostic and keep scanning instead of cutting the joined blob mid-line.
        cost = len(hint) + (1 if out_lines else 0)
        if used + cost > STATIC_HINT_MAX_CHARS:
            continue
        out_lines.append(hint)
        used += cost
        if len(out_lines) >= STATIC_HINT_MAX_LINES:
            break
    return "\n".join(out_lines)


def read_text_file(path: str, default: str = "") -> str:
    """Read a UTF-8 text file, returning `default` when it is missing or unreadable (no leaked handles)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return default


def write_json_summary(
    path: str,
    candidates: list[dict],
    effort: int,
    security_attention: bool,
    has_partial_failure: bool,
    max_findings: int = 8,
    api_key: str = "",
) -> None:
    """Write a machine-readable review summary so prompt/model changes can be benchmarked offline."""
    if not path:
        return
    published = rank_candidates(candidates, max_findings=max_findings)
    verdict, _ = compute_verdict(published, security_attention, has_partial_failure)
    published_ids = {id(c) for c in published}
    payload = {
        "verdict": verdict,
        "effort": max(1, min(5, int(effort))),
        "security_attention": bool(security_attention),
        "partial_coverage": bool(has_partial_failure),
        "candidates": [
            {
                "path": c.get("path"),
                "start": c.get("start"),
                "end": c.get("end"),
                "severity": c.get("severity"),
                # Never fabricate a confidence: `None` means the Judge pass did not verify this candidate.
                "confidence": _optional_confidence(c),
                # Redacted exactly like the published markdown: the JSON artifact is an uploaded review output.
                "title": redact_secret(c.get("rest") or "", api_key),
                "body": redact_secret(c.get("body_text") or "", api_key),
                "published": id(c) in published_ids,
            }
            for c in candidates
        ],
    }
    try:
        with open(path, "w", encoding="utf-8") as jfh:
            json.dump(payload, jfh, indent=2, ensure_ascii=False)
            jfh.write("\n")
        print(f"Wrote {path} ({len(payload['candidates'])} candidate(s)).")
    except OSError as exc:
        sys.stderr.write(f"Failed to write --json-out summary to {path}: {exc}\n")


def collect_static_hints_step() -> int:
    """`--collect-hints`: run the diff-scoped static probes in a credential-free step and persist the hints.

    Runs BEFORE any model credential is loaded, so `PI_REVIEW_LINT_CMD` never coexists with `PI_API_KEY`
    or `PI_GCP_CREDENTIALS_JSON`. The result is always written (even when empty) so the later review step
    can trust its presence and never re-spawn an external probe from a credential-holding process.
    """
    temp = os.environ.get("RUNNER_TEMP", "/tmp")
    diff_path = os.path.join(temp, "diff.patch")
    meta_path = os.path.join(temp, "pr-meta.json")
    hints_path = os.path.join(temp, "static-hints.md")
    try:
        with open(diff_path, encoding="utf-8", errors="replace") as dfh:
            diff_text = dfh.read()
    except OSError as exc:
        sys.stderr.write(f"[static-hints] Could not read diff file {diff_path}: {exc}\n")
        # Honor the ``always writes the hints file`` contract so the review step never falls back to
        # collecting hints in-process (with live model credentials in scope).
        try:
            with open(hints_path, "w", encoding="utf-8") as hfh:
                hfh.write("")
        except OSError as write_exc:
            sys.stderr.write(f"[static-hints] Could not write {hints_path}: {write_exc}\n")
            return 1
        return 0
    meta = {}
    try:
        meta = json.loads(read_text_file(meta_path) or "{}") or {}
    except (ValueError, TypeError):
        meta = {}
    hints = ""
    try:
        parsed_files = fetch_pr_context.parse_annotated_files(diff_text, meta.get("gitattributes_globs") or [])
        hints = collect_diff_static_hints(
            diff_text,
            [f["path"] for f in parsed_files],
            worktree_root=".",
            custom_lint_cmd=os.environ.get("PI_REVIEW_LINT_CMD") or "",
        )
    except Exception as exc:  # static hints must never break the step
        sys.stderr.write(f"[static-hints] skipped: {exc}\n")
    try:
        with open(hints_path, "w", encoding="utf-8") as hfh:
            hfh.write(hints)
    except OSError as exc:
        sys.stderr.write(f"[static-hints] Could not write {hints_path}: {exc}\n")
        return 1
    print(f"[static-hints] {len(hints.splitlines())} diff-adjacent diagnostic(s) collected.")
    return 0


def main() -> int:
    phase = "all"
    dry_run = False
    collect_hints = False
    json_out_path = ""
    argv = sys.argv[1:]
    i_arg = 0
    while i_arg < len(argv):
        arg = argv[i_arg]
        if arg == "--phase" and i_arg + 1 < len(argv):
            phase = argv[i_arg + 1].strip().lower()
            i_arg += 2
            continue
        if arg.startswith("--phase="):
            phase = arg.split("=", 1)[1].strip().lower()
        elif arg == "--json-out" and i_arg + 1 < len(argv):
            json_out_path = argv[i_arg + 1].strip()
            i_arg += 2
            continue
        elif arg.startswith("--json-out="):
            json_out_path = arg.split("=", 1)[1].strip()
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--collect-hints":
            collect_hints = True
        i_arg += 1
    # Runs credential-free and returns before any model credential is read into this process.
    if collect_hints:
        return collect_static_hints_step()
    # `--dry-run` (without an explicit single phase) runs find + judge end-to-end in one local invocation.
    dry_run_inline = bool(dry_run and phase not in ("find", "judge"))

    temp = os.environ.get("RUNNER_TEMP", "/tmp")
    stage_path = os.path.join(temp, "review-stage.json")
    api_key = os.environ.get("PI_API_KEY") or ""
    api_key_env = os.environ.get("PI_API_KEY_ENV") or "OPENCODE_API_KEY"
    ambient_key = os.environ.get(api_key_env) or ""
    gcp_project = (
        os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("GCLOUD_PROJECT")
        or os.environ.get("PI_GCP_PROJECT")
        or ""
    )
    gcp_api_key = os.environ.get("GOOGLE_CLOUD_API_KEY") or ""
    if api_key:
        os.environ[api_key_env] = api_key
    elif not ambient_key and not gcp_project and not gcp_api_key:
        sys.stderr.write("No model credentials configured (PI_API_KEY and GOOGLE_CLOUD_PROJECT are both empty)\n")
        return 1

    primary_model = os.environ.get("PI_MODEL") or "opencode-go/deepseek-v4.1-flash"
    wingman_model = (os.environ.get("PI_WINGMAN_MODEL") or "").strip()
    fallback_model = os.environ.get("PI_FALLBACK_MODEL") or ""
    thinking = os.environ.get("PI_THINKING") or "high"
    review_tools = os.environ.get("PI_REVIEW_TOOLS") or "read,grep,find,ls"
    timeout_input = os.environ.get("PI_REVIEW_TIMEOUT_MINUTES") or "auto"
    max_parallel = max(1, int(os.environ.get("PI_MAX_PARALLEL_BUNDLES") or "3"))
    judge_enabled = (os.environ.get("PI_JUDGE_PASS") or "true").strip().lower() == "true"
    review_depth = (os.environ.get("PI_REVIEW_DEPTH") or "standard").strip().lower()
    comment_id_raw = os.environ.get("COMMENT_ID") or ""
    comment_id = int(comment_id_raw) if comment_id_raw.isdigit() else None

    brief_template_path = os.path.join(temp, "brief-template.md")
    rubric_path = os.path.join(temp, "rubric.md")
    scoped_rules_path = os.path.join(temp, "scoped-rules.md")
    diff_path = os.path.join(temp, "diff.patch")
    meta_path = os.path.join(temp, "pr-meta.json")
    judge_prompt_path = os.path.join(temp, "pi-action", "prompts", "judge.md")

    meta = json.loads(read_text_file(meta_path) or "{}")
    scoped_rules_md = read_text_file(scoped_rules_path)
    # Model inversion: which family authored the PR (populated by `fetch_pr_context.py` for bot-authored PRs).
    ai_author_family = (meta.get("ai_author_family") or "").strip().lower()

    def run_judge_verification(
        cands: list[dict], deadline_mono: float, security_attention: bool = False
    ) -> tuple[list[dict], bool, bool]:
        """Return `(filtered, judge_failed, judge_partial)`.

        `judge_failed` is reserved for a TOTAL Judge failure (zero usable decisions, so `--phase judge`
        exits `1`); partial coverage (some candidates decided, some not) keeps `judge_failed=False` so the
        step succeeds while `judge_partial=True` marks the published review as partial coverage.
        """
        judge_prompt = read_text_file(judge_prompt_path)
        cand_paths = list(dict.fromkeys(c["path"] for c in cands))
        judge_rules = fetch_pr_context.collect_scoped_rules(cand_paths) or scoped_rules_md
        judge_input = build_judge_input(
            cands,
            judge_prompt,
            gql_data=meta.get("graphql"),
            scoped_rules_md=judge_rules,
            team_learnings=meta.get("team_learnings") or "",
        )
        base_judge_models = [
            m for m in (primary_model, primary_model, wingman_model, fallback_model) if m
        ]
        # Model inversion: if the PR was authored by the Lead's family, judge with the wingman first.
        if (
            ai_author_family
            and wingman_model
            and infer_model_family(primary_model) == ai_author_family
        ):
            wingman_family = infer_model_family(wingman_model)
            if wingman_family and wingman_family != ai_author_family:
                base_judge_models = [wingman_model, *base_judge_models]
        judge_models = list(dict.fromkeys(base_judge_models))
        # Keep unique models while allowing one retry on the first model before fallback
        if len(judge_models) == 1:
            judge_models = [judge_models[0], judge_models[0]]
        judge_tools = (os.environ.get("PI_JUDGE_TOOLS") or "read,grep,find,ls").strip()
        judge_thinking = judge_thinking_level(thinking, security_attention, cands)
        judge_raw = invoke_pi(
            prompt_text=judge_input,
            model_candidates=judge_models,
            thinking=judge_thinking,
            tools_arg=judge_tools,
            rubric_path=rubric_path,
            attempt_timeout_sec=240,
            deadline_monotonic=deadline_mono,
            label="judge",
            require_decisions_json=True,
        )
        decisions = extract_json_object(judge_raw) if judge_raw else None
        if decisions and isinstance(decisions.get("decisions"), list):
            # A truncated/partial Judge answer must never masquerade as full coverage: any candidate without a
            # fully validated decision row (same validator `apply_judge_decisions` uses) marks the run partial.
            valid_by_idx = parse_validated_judge_decisions(decisions, len(cands))
            missing_any = any(idx not in valid_by_idx for idx in range(len(cands)))
            if len(valid_by_idx) > 0:
                before_n = len(cands)
                filtered = apply_judge_decisions(cands, decisions)
                print(f"[judge] Kept {len(filtered)}/{before_n} findings.")
                if missing_any:
                    undecided = sum(1 for idx in range(len(cands)) if idx not in valid_by_idx)
                    print(f"[judge] {undecided} candidate(s) had no Judge decision; marking partial coverage.")
                # At least one candidate was verified: the pass is usable, so `--phase judge` exits `0`
                # while `judge_partial` still surfaces the reduced coverage in the verdict/notes/JSON.
                return filtered, False, missing_any
            if cands:
                # The Judge answered but not a single decision row validated: total failure.
                return apply_judge_decisions(cands, decisions), True, True
            return cands, False, False
        return (apply_judge_decisions(cands, decisions) if decisions else cands), True, True

    review_out_path = os.path.join(temp, "review.md")

    if phase == "judge":
        if not os.path.isfile(stage_path):
            return 0 if os.path.isfile(review_out_path) else 1
        stage = json.loads(read_text_file(stage_path))
        if not stage.get("judge_pending"):
            return 0
        all_candidates = stage.get("all_candidates") or []
        judge_partial = False
        max_effort = int(stage.get("max_effort") or 1)
        any_sec = bool(stage.get("any_sec"))
        pr_desc = stage.get("pr_desc")
        notes = stage.get("notes") or []
        has_partial = bool(stage.get("has_partial"))
        num_bundles = int(stage.get("num_bundles") or 1)
        deadline = time.monotonic() + max(60, int(stage.get("remaining_sec") or 240))
        judge_failed = False
        if judge_enabled and all_candidates and os.path.isfile(judge_prompt_path):
            all_candidates, judge_failed, judge_partial = run_judge_verification(
                all_candidates, deadline, security_attention=any_sec
            )
        if judge_failed or judge_partial:
            # Unverified finder candidates are partial coverage, not a clean full-coverage review:
            # say so in the verdict/notes so `post_review.py` refuses to auto-resolve open threads.
            has_partial = True
            note = (
                "> ⚠️ **Judge pass interrupted (partial coverage):** "
                "publishing unverified finder candidates."
            )
            if note not in notes:
                notes.append(note)
        max_findings = 8 if num_bundles == 1 else min(15, 6 + 2 * num_bundles)
        final_md = redact_secret(
            assemble_review_markdown(
                candidates=all_candidates,
                effort=max_effort,
                security_attention=any_sec,
                extra_notes=notes,
                pr_description=pr_desc,
                max_findings=max_findings,
                has_partial_failure=has_partial,
            ),
            api_key,
        )
        with open(review_out_path, "w", encoding="utf-8") as rfh:
            rfh.write(final_md)
        print(f"Wrote {review_out_path} ({len(final_md)} bytes, {min(len(all_candidates), max_findings)} findings).")
        write_json_summary(
            json_out_path,
            all_candidates,
            max_effort,
            any_sec,
            has_partial,
            max_findings=max_findings,
            api_key=api_key,
        )
        return 1 if judge_failed else 0

    brief_template = read_text_file(brief_template_path)
    # A missing/unreadable diff must never look like "no findings" (which would publish "looks good").
    try:
        with open(diff_path, encoding="utf-8", errors="replace") as dfh:
            diff_text = dfh.read()
    except OSError as exc:
        sys.stderr.write(f"Could not read required diff file {diff_path}: {exc}\n")
        return 1
    gitattributes_globs = meta.get("gitattributes_globs") or []
    failed_ci_logs = meta.get("failed_ci_logs") or ""
    extra_direct_issues = meta.get("extra_direct_issues") or []
    if meta.get("has_deep_label"):
        review_depth = "deep"

    parsed_files = fetch_pr_context.parse_annotated_files(diff_text, gitattributes_globs)
    if not parsed_files:
        empty_md = (
            "## Review by Huggy\n\n"
            "**Verdict:** looks good\n"
            "**Effort:** 1 · **Security:** No issues\n\n"
            "No reviewable source files changed in this diff (only lockfiles, generated files, or deletions).\n"
        )
        with open(review_out_path, "w", encoding="utf-8") as efh:
            efh.write(empty_md)
        open(stage_path, "w", encoding="utf-8").write(json.dumps({"judge_pending": False, "num_candidates": 0}))
        print("Skipped LLM call: 0 reviewable files after filtering.")
        return 0

    blast_radius = compute_blast_radius([f["path"] for f in parsed_files])
    bundles = rank_bundles_by_risk(bundle_review_files(parsed_files), blast_radius)
    lenses: list[tuple[str, str]] = (
        [("logic", DEEP_LOGIC_LENS), ("security", DEEP_SECURITY_LENS)]
        if review_depth == "deep"
        else [("standard", "")]
    )
    total_passes = len(bundles) * len(lenses)
    total_lines = sum(f["changed_lines"] for f in parsed_files)
    total_budget_sec, per_bundle_sec = compute_timeout_budget(
        timeout_input, total_passes, total_lines, max_parallel
    )
    deadline = time.monotonic() + total_budget_sec
    pool_desc = f"lead={primary_model}" + (f", wingman={wingman_model}" if wingman_model else "") + (f", fallback={fallback_model}" if fallback_model else "")
    print(
        f"Review plan: {len(parsed_files)} files ({total_lines} changed lines) -> "
        f"{len(bundles)} risk-ranked bundle(s) x {len(lenses)} lens(es) ({review_depth}), "
        f"parallel={min(max_parallel, total_passes)}, budget={total_budget_sec // 60}m ({pool_desc})."
    )

    # The credential-free `--collect-hints` step always writes this file; reading it here means the
    # credential-holding review process never spawns an external lint subprocess.
    static_hints_path = os.path.join(temp, "static-hints.md")
    static_hints = ""
    if os.path.isfile(static_hints_path):
        static_hints = read_text_file(static_hints_path)
    else:
        try:
            static_hints = collect_diff_static_hints(
                diff_text,
                [f["path"] for f in parsed_files],
                worktree_root=".",
                custom_lint_cmd=os.environ.get("PI_REVIEW_LINT_CMD") or "",
            )
        except Exception as exc:  # pragma: no cover - static hints must never break a review
            sys.stderr.write(f"[static-hints] skipped: {exc}\n")
    if static_hints:
        print(f"[static-hints] {len(static_hints.splitlines())} diff-adjacent diagnostic(s) collected.")
    git_bugfix_history = meta.get("git_bugfix_history") or ""

    def run_pass(idx: int, b_files: list[dict], lens_name: str, lens_suffix: str) -> tuple[int, str, str | None]:
        b_paths = {f["path"] for f in b_files}
        siblings = [f for f in parsed_files if f["path"] not in b_paths]
        b_diff_path = os.path.join(temp, f"diff-numbered-b{idx}-{lens_name}.patch")
        role_name, worker_candidates = select_worker_candidates(
            idx, primary_model, wingman_model, fallback_model, ai_author_family
        )
        label = f"Bundle {idx + 1}/{len(bundles)} ({role_name})" if len(bundles) > 1 else ""
        b_scoped_rules = fetch_pr_context.collect_scoped_rules(list(b_paths)) if len(bundles) > 1 else scoped_rules_md
        # Deep-mode positional-bias mitigation: the two parallel lenses read multi-file bundles in opposite order.
        ordered_b_files = list(reversed(b_files)) if (lens_name == "security" and len(b_files) > 1) else b_files
        ctx_md = fetch_pr_context.format_pr_context(
            meta.get("graphql") or {},
            comment_id=comment_id,
            diff_text=diff_text,
            incremental_diff_text=meta.get("incremental_diff") or "",
            last_reviewed_sha=meta.get("last_reviewed_sha"),
            annotated_diff_path=b_diff_path,
            bundle_files=ordered_b_files,
            sibling_files=siblings if len(bundles) > 1 else None,
            bundle_label=label,
            extra_generated_globs=gitattributes_globs,
            scoped_rules_md=b_scoped_rules,
            failed_ci_logs=failed_ci_logs,
            extra_direct_issues=extra_direct_issues,
            blast_radius=blast_radius,
            team_learnings=meta.get("team_learnings") or "",
            symbol_callers=meta.get("symbol_callers") or "",
            static_hints=static_hints,
            git_bugfix_history=git_bugfix_history,
        )
        include_desc = len(bundles) == 1 and lens_name in ("standard", "logic")
        t_template = brief_template if include_desc else strip_pr_description_section(brief_template)
        if lens_suffix:
            t_template = t_template + lens_suffix
        full_prompt = f"{t_template}\n\n{ctx_md}" if ctx_md else t_template
        out = invoke_pi(
            prompt_text=full_prompt,
            model_candidates=worker_candidates,
            thinking=thinking,
            tools_arg=review_tools,
            rubric_path=rubric_path,
            attempt_timeout_sec=per_bundle_sec,
            deadline_monotonic=deadline,
            label=f"bundle-{idx + 1}/{len(bundles)}-{lens_name}-{role_name}",
            require_verdict=True,
        )
        return idx, lens_name, out

    pass_tasks = [(i, b, l_name, l_sfx) for i, b in enumerate(bundles) for l_name, l_sfx in lenses]
    outputs_by_bundle: dict[int, list[str]] = {i: [] for i in range(len(bundles))}
    workers = min(max_parallel, len(pass_tasks))
    if workers <= 1:
        for i, b, l_name, l_sfx in pass_tasks:
            _, _, out = run_pass(i, b, l_name, l_sfx)
            if out:
                outputs_by_bundle[i].append(out)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(run_pass, i, b, l_name, l_sfx) for i, b, l_name, l_sfx in pass_tasks]
            for fut in concurrent.futures.as_completed(futs):
                i, _, out = fut.result()
                if out:
                    outputs_by_bundle[i].append(out)

    succeeded = [i for i in range(len(bundles)) if outputs_by_bundle[i]]
    failed = [i for i in range(len(bundles)) if not outputs_by_bundle[i]]
    incomplete_lenses = [
        i for i in succeeded if len(outputs_by_bundle[i]) < len(lenses)
    ]
    if not succeeded:
        sys.stderr.write("All review bundles failed.\n")
        return 1

    all_candidates: list[dict] = []
    seen_cand_keys: set[tuple[str, int, int, str]] = set()
    max_effort = 1
    any_sec = False
    pr_desc: str | None = None
    notes: list[str] = []

    for i in succeeded:
        for pass_idx, raw_out in enumerate(outputs_by_bundle[i]):
            parsed = parse_raw_candidates(raw_out)
            for cand in parsed["candidates"]:
                ckey = (cand["path"], cand["start"], cand["end"], (cand.get("rest") or "").lower())
                if ckey not in seen_cand_keys:
                    seen_cand_keys.add(ckey)
                    all_candidates.append(cand)
            max_effort = max(max_effort, parsed["effort"])
            any_sec = any_sec or parsed["security_attention"]
            if i == 0 and pr_desc is None and parsed["pr_description"]:
                pr_desc = parsed["pr_description"]
            if len(bundles) == 1 and pass_idx == 0 and parsed["intro_lines"] and not parsed["candidates"]:
                notes.extend(parsed["intro_lines"])

    has_partial = bool(failed or incomplete_lenses)
    if failed or incomplete_lenses:
        bad_idxs = list(dict.fromkeys([*failed, *incomplete_lenses]))
        missed_paths = list(dict.fromkeys(f["path"] for i in bad_idxs for f in bundles[i]))[:8]
        missed_str = ", ".join(f"`{p}`" for p in missed_paths)
        notes.append(
            f"> ⚠️ **Partial coverage:** some review passes timed out within the budget "
            f"(affected files: {missed_str})."
        )

    max_findings = 8 if len(bundles) == 1 else min(15, 6 + 2 * len(bundles))
    will_judge = bool(
        judge_enabled
        and all_candidates
        and os.path.isfile(judge_prompt_path)
        and ((deadline - time.monotonic()) > 45 or dry_run_inline)
    )
    if phase == "find":
        with open(stage_path, "w", encoding="utf-8") as sfh:
            json.dump(
                {
                    "judge_pending": will_judge,
                    "num_candidates": len(all_candidates),
                    "all_candidates": all_candidates,
                    "max_effort": max_effort,
                    "any_sec": any_sec,
                    "pr_desc": pr_desc,
                    "notes": notes,
                    "has_partial": has_partial,
                    "num_bundles": len(bundles),
                    "remaining_sec": max(60, int(deadline - time.monotonic())),
                },
                sfh,
            )
        if will_judge:
            provisional_md = redact_secret(
                assemble_review_markdown(
                    candidates=all_candidates,
                    effort=max_effort,
                    security_attention=any_sec,
                    extra_notes=notes,
                    pr_description=pr_desc,
                    max_findings=max_findings,
                    # These candidates have not run through the Judge yet, so the provisional artifact is
                    # always partial coverage regardless of the find-wave state.
                    has_partial_failure=True,
                ),
                api_key,
            )
            with open(review_out_path, "w", encoding="utf-8") as pfh:
                pfh.write(provisional_md)
            write_json_summary(
                json_out_path,
                all_candidates,
                max_effort,
                any_sec,
                # Same reasoning as the provisional markdown above: no candidate has been through the
                # Judge, so this artifact must never claim full coverage.
                True,
                max_findings=max_findings,
                api_key=api_key,
            )
            print(f"[find] Saved {len(all_candidates)} candidate(s) for precision Judge pass.")
            return 0

    if will_judge:
        judge_deadline = deadline
        if dry_run_inline:
            # `--dry-run` runs find + judge inline, so the find wave must not eat the Judge budget.
            judge_deadline = max(deadline, time.monotonic() + 240)
        all_candidates, judge_failed_all, judge_partial_all = run_judge_verification(
            all_candidates, judge_deadline, security_attention=any_sec
        )
        if judge_failed_all or judge_partial_all:
            notes.append(
                "> ⚠️ **Judge pass interrupted (partial coverage):** "
                "publishing unverified finder candidates."
            )
            # Unverified candidates are partial coverage, not a clean full-coverage review.
            has_partial = True

    final_md = assemble_review_markdown(
        candidates=all_candidates,
        effort=max_effort,
        security_attention=any_sec,
        extra_notes=notes,
        pr_description=pr_desc,
        max_findings=max_findings,
        has_partial_failure=has_partial,
    )
    final_md = redact_secret(final_md, api_key)
    with open(review_out_path, "w", encoding="utf-8") as fh:
        fh.write(final_md)
    print(f"Wrote {review_out_path} ({len(final_md)} bytes, {min(len(all_candidates), max_findings)} findings).")
    write_json_summary(
        json_out_path,
        all_candidates,
        max_effort,
        any_sec,
        has_partial,
        max_findings=max_findings,
        api_key=api_key,
    )
    if dry_run_inline:
        sys.stdout.write("\n---- dry-run review ----\n")
        sys.stdout.write(final_md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
