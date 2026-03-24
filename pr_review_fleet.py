#!/usr/bin/env python3
"""
PR Review Fleet — Review a GitHub PR using 4 frontier models via GitHub Copilot CLI.

Spawns parallel Copilot CLI instances in autopilot mode, each with a different
frontier model, consolidates their findings, and outputs issues ranked by
severity along with an approval recommendation.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import textwrap
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Optional


# ── Models ──────────────────────────────────────────────────────────────────────

DEFAULT_MODELS = [
    "claude-opus-4.6",
    "claude-sonnet-4.5",
    "gpt-5.4",
    "gemini-3-pro-preview",
]


# ── Severity ────────────────────────────────────────────────────────────────────

class Severity(IntEnum):
    CRITICAL = 1
    HIGH = 2
    MEDIUM = 3
    LOW = 4
    INFO = 5

    @classmethod
    def from_str(cls, s: str) -> "Severity":
        return cls[s.upper()]

    @property
    def color(self) -> str:
        return {
            Severity.CRITICAL: "\033[91m",  # bright red
            Severity.HIGH:     "\033[31m",  # red
            Severity.MEDIUM:   "\033[33m",  # yellow
            Severity.LOW:      "\033[36m",  # cyan
            Severity.INFO:     "\033[90m",  # gray
        }[self]

    @property
    def emoji(self) -> str:
        return {
            Severity.CRITICAL: "🔴",
            Severity.HIGH:     "🟠",
            Severity.MEDIUM:   "🟡",
            Severity.LOW:      "🔵",
            Severity.INFO:     "⚪",
        }[self]


# ── Data ────────────────────────────────────────────────────────────────────────

@dataclass
class Issue:
    severity: Severity
    title: str
    description: str
    file: Optional[str] = None
    line: Optional[int] = None
    model: str = ""


@dataclass
class ModelReview:
    model: str
    issues: list[Issue] = field(default_factory=list)
    summary: str = ""
    recommendation: str = ""
    raw_output: str = ""
    error: Optional[str] = None


# ── PR URL parsing ──────────────────────────────────────────────────────────────

def parse_pr_url(url: str) -> tuple[str, str, int]:
    """Extract (owner, repo, pr_number) from a GitHub PR URL."""
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)", url.strip())
    if not m:
        raise ValueError(
            f"Invalid GitHub PR URL: {url}\n"
            "Expected format: https://github.com/owner/repo/pull/123"
        )
    return m.group(1), m.group(2), int(m.group(3))


# ── Prompt ──────────────────────────────────────────────────────────────────────

def build_review_prompt(owner: str, repo: str, pr_number: int) -> str:
    return textwrap.dedent(f"""\
        You are a senior staff engineer performing a thorough code review.

        Review the pull request: https://github.com/{owner}/{repo}/pull/{pr_number}

        Steps:
        1. Fetch the PR details (title, description, author).
        2. Fetch the full diff / changed files.
        3. Analyze every changed file for:
           - Bugs, logic errors, race conditions
           - Security vulnerabilities (injection, auth bypass, secrets, XSS, etc.)
           - Performance regressions (N+1 queries, unbounded loops, memory leaks)
           - Missing or inadequate error handling
           - Breaking API / behavioral changes
           - Test coverage gaps
           - Code quality (readability, naming, duplication)

        Output your findings as **only** a JSON object (no markdown fences, no extra
        text before or after) with this exact schema:

        {{
          "issues": [
            {{
              "severity": "critical | high | medium | low | info",
              "title": "Short issue title",
              "description": "Detailed explanation of the problem and suggested fix",
              "file": "path/to/file.ext or null if general",
              "line": 42
            }}
          ],
          "summary": "One-paragraph overall assessment of the PR",
          "recommendation": "approve | request_changes | comment"
        }}

        Rules:
        - severity MUST be one of: critical, high, medium, low, info
        - recommendation MUST be one of: approve, request_changes, comment
        - If there are no issues, return an empty issues array
        - Output ONLY valid JSON, nothing else
    """)


# ── Run one model ───────────────────────────────────────────────────────────────

async def run_model_review(
    model: str,
    prompt: str,
    timeout_seconds: int,
    copilot_path: str,
) -> ModelReview:
    """Spawn a Copilot CLI instance for one model and capture its output."""
    review = ModelReview(model=model)
    cmd = [
        copilot_path,
        "-p", prompt,
        "--model", model,
        "--autopilot",
        "--allow-all",
        "--no-ask-user",
        "-s",
        "--output-format", "text",
        "--no-color",
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "NO_COLOR": "1"},
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_seconds
        )
        raw = stdout_bytes.decode("utf-8", errors="replace")
        review.raw_output = raw

        parsed = _extract_json(raw)
        if parsed is None:
            review.error = "Could not extract JSON from model output"
            return review

        for item in parsed.get("issues", []):
            try:
                sev = Severity.from_str(item.get("severity", "info"))
            except (KeyError, ValueError):
                sev = Severity.INFO
            review.issues.append(Issue(
                severity=sev,
                title=item.get("title", "Untitled"),
                description=item.get("description", ""),
                file=item.get("file"),
                line=item.get("line"),
                model=model,
            ))
        review.summary = parsed.get("summary", "")
        review.recommendation = parsed.get("recommendation", "comment")
    except asyncio.TimeoutError:
        review.error = f"Timed out after {timeout_seconds}s"
    except Exception as e:
        review.error = str(e)

    return review


def _extract_json(text: str) -> Optional[dict]:
    """Try to pull a JSON object out of model output (handles markdown fences)."""
    # Strip markdown code fences if present
    text = re.sub(r"```json\s*", "", text)
    text = re.sub(r"```\s*", "", text)

    # Find the outermost { ... }
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    end = start
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    try:
        return json.loads(text[start:end])
    except json.JSONDecodeError:
        return None


# ── Consolidation & dedup ───────────────────────────────────────────────────────

def consolidate_issues(reviews: list[ModelReview]) -> list[Issue]:
    """Merge issues from all models, deduplicate near-matches, sort by severity."""
    all_issues: list[Issue] = []
    for r in reviews:
        all_issues.extend(r.issues)

    # Simple dedup: same file + similar title → keep highest severity
    deduped: dict[str, Issue] = {}
    for issue in all_issues:
        key = _dedup_key(issue)
        if key in deduped:
            existing = deduped[key]
            if issue.severity < existing.severity:  # lower enum = higher sev
                issue.description += f"\n\n(Also flagged by {existing.model})"
                deduped[key] = issue
            else:
                existing.description += f"\n\n(Also flagged by {issue.model})"
        else:
            deduped[key] = issue

    return sorted(deduped.values(), key=lambda i: i.severity)


def _dedup_key(issue: Issue) -> str:
    title_norm = re.sub(r"\s+", " ", issue.title.lower().strip())
    return f"{issue.file or ''}::{title_norm[:60]}"


def compute_recommendation(reviews: list[ModelReview], issues: list[Issue]) -> str:
    """Decide overall recommendation based on model votes and issue severity."""
    votes = {"approve": 0, "request_changes": 0, "comment": 0}
    for r in reviews:
        rec = r.recommendation.lower().replace(" ", "_")
        if rec in votes:
            votes[rec] += 1
        else:
            votes["comment"] += 1

    has_critical = any(i.severity == Severity.CRITICAL for i in issues)
    has_high = any(i.severity == Severity.HIGH for i in issues)

    if has_critical:
        return "REQUEST CHANGES"
    if has_high and votes["request_changes"] >= 2:
        return "REQUEST CHANGES"
    if votes["approve"] >= 3 and not has_high:
        return "APPROVE"
    if votes["request_changes"] >= 2:
        return "REQUEST CHANGES"
    return "COMMENT (needs further review)"


# ── Output formatting ──────────────────────────────────────────────────────────

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"


def print_results(
    pr_url: str,
    reviews: list[ModelReview],
    issues: list[Issue],
    recommendation: str,
    use_color: bool = True,
) -> None:
    if not use_color:
        _print_results_plain(pr_url, reviews, issues, recommendation)
        return

    hr = "─" * 78
    print(f"\n{BOLD}{'═' * 78}{RESET}")
    print(f"{BOLD}  PR REVIEW FLEET — RESULTS{RESET}")
    print(f"{BOLD}{'═' * 78}{RESET}")
    print(f"  PR: {pr_url}\n")

    # Model status
    print(f"{BOLD}  Models:{RESET}")
    for r in reviews:
        status = "\033[32m✓\033[0m" if not r.error else f"\033[31m✗ {r.error}\033[0m"
        issues_count = len(r.issues)
        rec = r.recommendation or "n/a"
        print(f"    {status}  {r.model:<28}  {issues_count} issues  →  {rec}")
    print()

    # Issues
    if not issues:
        print(f"  \033[32m✅ No issues found — all models agree the PR looks good.\033[0m\n")
    else:
        print(f"{BOLD}  Issues ({len(issues)} total, sorted by severity):{RESET}")
        print(f"  {hr}")
        for idx, issue in enumerate(issues, 1):
            sev = issue.severity
            print(f"  {sev.emoji} {sev.color}{BOLD}[{sev.name}]{RESET}  {issue.title}")
            if issue.file:
                loc = f"    📄 {issue.file}"
                if issue.line:
                    loc += f":{issue.line}"
                print(f"{DIM}{loc}{RESET}")
            wrapped = textwrap.fill(issue.description.split("\n")[0], width=74, initial_indent="    ", subsequent_indent="    ")
            print(f"{DIM}{wrapped}{RESET}")
            print(f"{DIM}    — {issue.model}{RESET}")
            if idx < len(issues):
                print()
        print(f"  {hr}\n")

    # Summaries
    print(f"{BOLD}  Model Summaries:{RESET}")
    for r in reviews:
        if r.summary:
            print(f"    [{r.model}]")
            wrapped = textwrap.fill(r.summary, width=72, initial_indent="      ", subsequent_indent="      ")
            print(wrapped)
            print()

    # Recommendation
    if "APPROVE" in recommendation:
        rec_color = "\033[32m"
    elif "REQUEST" in recommendation:
        rec_color = "\033[31m"
    else:
        rec_color = "\033[33m"

    print(f"{BOLD}{'═' * 78}{RESET}")
    print(f"  {BOLD}Recommendation:  {rec_color}{recommendation}{RESET}")
    print(f"{BOLD}{'═' * 78}{RESET}\n")


def _print_results_plain(
    pr_url: str,
    reviews: list[ModelReview],
    issues: list[Issue],
    recommendation: str,
) -> None:
    print(f"\n{'=' * 78}")
    print(f"  PR REVIEW FLEET — RESULTS")
    print(f"{'=' * 78}")
    print(f"  PR: {pr_url}\n")

    print(f"  Models:")
    for r in reviews:
        status = "OK" if not r.error else f"ERROR: {r.error}"
        print(f"    [{status}]  {r.model:<28}  {len(r.issues)} issues  ->  {r.recommendation or 'n/a'}")
    print()

    if not issues:
        print(f"  No issues found — all models agree the PR looks good.\n")
    else:
        print(f"  Issues ({len(issues)} total, sorted by severity):")
        print(f"  {'-' * 74}")
        for idx, issue in enumerate(issues, 1):
            print(f"  [{issue.severity.name}]  {issue.title}")
            if issue.file:
                loc = f"    File: {issue.file}"
                if issue.line:
                    loc += f":{issue.line}"
                print(loc)
            print(textwrap.fill(issue.description.split("\n")[0], width=74,
                                initial_indent="    ", subsequent_indent="    "))
            print(f"    — {issue.model}")
            if idx < len(issues):
                print()
        print(f"  {'-' * 74}\n")

    print(f"  Model Summaries:")
    for r in reviews:
        if r.summary:
            print(f"    [{r.model}]")
            print(textwrap.fill(r.summary, width=72, initial_indent="      ", subsequent_indent="      "))
            print()

    print(f"{'=' * 78}")
    print(f"  Recommendation:  {recommendation}")
    print(f"{'=' * 78}\n")


# ── JSON export ─────────────────────────────────────────────────────────────────

def export_json(
    pr_url: str,
    reviews: list[ModelReview],
    issues: list[Issue],
    recommendation: str,
) -> dict:
    return {
        "pr_url": pr_url,
        "models": [
            {
                "model": r.model,
                "issues_count": len(r.issues),
                "recommendation": r.recommendation,
                "summary": r.summary,
                "error": r.error,
            }
            for r in reviews
        ],
        "issues": [
            {
                "severity": i.severity.name.lower(),
                "title": i.title,
                "description": i.description,
                "file": i.file,
                "line": i.line,
                "model": i.model,
            }
            for i in issues
        ],
        "recommendation": recommendation,
    }


# ── CLI entry point ─────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pr-review-fleet",
        description="Review a GitHub PR with 4 frontier models via Copilot CLI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            examples:
              python pr_review_fleet.py https://github.com/owner/repo/pull/42
              python pr_review_fleet.py https://github.com/owner/repo/pull/42 --json
              python pr_review_fleet.py https://github.com/owner/repo/pull/42 --models claude-opus-4.6 gpt-5.4
              python pr_review_fleet.py https://github.com/owner/repo/pull/42 --timeout 600
        """),
    )
    p.add_argument("pr_url", help="GitHub pull request URL")
    p.add_argument(
        "--models", nargs="+", default=DEFAULT_MODELS, metavar="MODEL",
        help=f"Models to use (default: {' '.join(DEFAULT_MODELS)})",
    )
    p.add_argument(
        "--timeout", type=int, default=300, metavar="SECS",
        help="Timeout per model in seconds (default: 300)",
    )
    p.add_argument(
        "--copilot-path", default="copilot", metavar="PATH",
        help="Path to the copilot CLI executable (default: copilot)",
    )
    p.add_argument(
        "--json", dest="json_output", action="store_true",
        help="Output results as JSON instead of formatted text",
    )
    p.add_argument(
        "--json-file", metavar="FILE",
        help="Write JSON results to a file",
    )
    p.add_argument(
        "--no-color", action="store_true",
        help="Disable color output",
    )
    p.add_argument(
        "--save-raw", metavar="DIR",
        help="Save raw model outputs to this directory for debugging",
    )
    return p


async def async_main(args: argparse.Namespace) -> int:
    owner, repo, pr_number = parse_pr_url(args.pr_url)
    prompt = build_review_prompt(owner, repo, pr_number)

    if not args.json_output:
        print(f"\n⚡ PR Review Fleet")
        print(f"   Reviewing: https://github.com/{owner}/{repo}/pull/{pr_number}")
        print(f"   Models:    {', '.join(args.models)}")
        print(f"   Timeout:   {args.timeout}s per model")
        print(f"\n   Launching {len(args.models)} parallel reviews...\n")

    # Run all models in parallel
    tasks = [
        run_model_review(model, prompt, args.timeout, args.copilot_path)
        for model in args.models
    ]
    reviews: list[ModelReview] = await asyncio.gather(*tasks)

    # Save raw outputs if requested
    if args.save_raw:
        os.makedirs(args.save_raw, exist_ok=True)
        for r in reviews:
            safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", r.model)
            path = os.path.join(args.save_raw, f"{safe_name}.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(r.raw_output or r.error or "")
            if not args.json_output:
                print(f"   📁 Saved raw output: {path}")

    # Check if all models failed
    successful = [r for r in reviews if r.error is None]
    if not successful:
        if args.json_output:
            print(json.dumps({"error": "All models failed", "details": [
                {"model": r.model, "error": r.error} for r in reviews
            ]}, indent=2))
        else:
            print("\n❌ All models failed:")
            for r in reviews:
                print(f"   • {r.model}: {r.error}")
            print("\nTry increasing --timeout or check your Copilot CLI auth.\n")
        return 1

    # Consolidate and output
    issues = consolidate_issues(reviews)
    recommendation = compute_recommendation(reviews, issues)

    if args.json_output:
        print(json.dumps(export_json(args.pr_url, reviews, issues, recommendation), indent=2))
    else:
        use_color = not args.no_color and sys.stdout.isatty()
        print_results(args.pr_url, reviews, issues, recommendation, use_color)

    if args.json_file:
        data = export_json(args.pr_url, reviews, issues, recommendation)
        with open(args.json_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        if not args.json_output:
            print(f"   📁 JSON results saved to: {args.json_file}")

    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        parse_pr_url(args.pr_url)
    except ValueError as e:
        parser.error(str(e))
    return asyncio.run(async_main(args))


if __name__ == "__main__":
    sys.exit(main())
