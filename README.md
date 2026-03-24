# PR Review Fleet

Review GitHub pull requests using 4 frontier AI models in parallel via [GitHub Copilot CLI](https://docs.github.com/copilot/concepts/agents/about-copilot-cli).

Each model independently reviews the PR, then results are consolidated — issues are deduplicated, ranked by severity, and an overall approval recommendation is computed.

## Prerequisites

- **Python 3.11+** (stdlib only — no pip dependencies)
- **GitHub Copilot CLI** installed and authenticated (`copilot` on PATH)
- **Experimental features** are used automatically (`--autopilot` flag)
- An active **Copilot subscription** with access to the desired models

## Usage

```bash
# Basic — review a PR with 4 default frontier models
python pr_review_fleet.py https://github.com/owner/repo/pull/123

# Custom models
python pr_review_fleet.py https://github.com/owner/repo/pull/123 \
  --models claude-opus-4.6 claude-sonnet-4.5 gpt-5.4 gemini-3-pro-preview

# JSON output (for piping / CI)
python pr_review_fleet.py https://github.com/owner/repo/pull/123 --json

# Save JSON to file
python pr_review_fleet.py https://github.com/owner/repo/pull/123 --json-file results.json

# Increase timeout for large PRs
python pr_review_fleet.py https://github.com/owner/repo/pull/123 --timeout 600

# Debug: save each model's raw output
python pr_review_fleet.py https://github.com/owner/repo/pull/123 --save-raw ./raw-outputs
```

## Default Models

| Model | Provider |
|-------|----------|
| `claude-opus-4.6` | Anthropic |
| `claude-sonnet-4.5` | Anthropic |
| `gpt-5.4` | OpenAI |
| `gemini-3-pro-preview` | Google |

Override with `--models model1 model2 ...` (any number of models).

## How It Works

1. **Parse** the PR URL into `owner/repo/pr_number`
2. **Spawn** one `copilot -p` process per model (all in parallel), each with:
   - `--autopilot` — lets the agent work through its full review autonomously
   - `--allow-all` — grants access to GitHub MCP tools (fetch PR diff, files, etc.)
   - `--no-ask-user` — fully autonomous, no interactive prompts
   - `-s` — silent mode (clean output, no stats)
3. **Parse** structured JSON output from each model
4. **Deduplicate** issues across models (same file + similar title → merge, keep highest severity)
5. **Sort** issues by severity: Critical → High → Medium → Low → Info
6. **Compute** a recommendation based on model votes and issue severity:
   - Any **critical** issue → `REQUEST CHANGES`
   - Majority vote for request_changes + high issues → `REQUEST CHANGES`
   - ≥3 models approve with no high/critical issues → `APPROVE`
   - Otherwise → `COMMENT (needs further review)`

## Output

### Terminal (default)

```
══════════════════════════════════════════════════════════════════════════════
  PR REVIEW FLEET — RESULTS
══════════════════════════════════════════════════════════════════════════════
  PR: https://github.com/owner/repo/pull/123

  Models:
    ✓  claude-opus-4.6                 3 issues  →  request_changes
    ✓  claude-sonnet-4.5               2 issues  →  request_changes
    ✓  gpt-5.4                         1 issues  →  approve
    ✓  gemini-3-pro-preview            2 issues  →  comment

  Issues (5 total, sorted by severity):
  ──────────────────────────────────────────────────────────────────────────
  🔴 [CRITICAL]  SQL injection in user search endpoint
    📄 src/api/users.py:42
    User input is interpolated directly into SQL query ...
    — claude-opus-4.6

  🟠 [HIGH]  Missing auth check on admin route
    ...
  ──────────────────────────────────────────────────────────────────────────

══════════════════════════════════════════════════════════════════════════════
  Recommendation:  REQUEST CHANGES
══════════════════════════════════════════════════════════════════════════════
```

### JSON (`--json`)

```json
{
  "pr_url": "https://github.com/owner/repo/pull/123",
  "models": [ ... ],
  "issues": [ ... ],
  "recommendation": "REQUEST CHANGES"
}
```

## Options

| Flag | Description |
|------|-------------|
| `pr_url` | GitHub PR URL (required positional arg) |
| `--models MODEL [...]` | Models to use (default: 4 frontier models) |
| `--timeout SECS` | Per-model timeout in seconds (default: 300) |
| `--copilot-path PATH` | Path to `copilot` executable (default: `copilot`) |
| `--json` | Output results as JSON |
| `--json-file FILE` | Also write JSON results to a file |
| `--no-color` | Disable color/emoji output |
| `--save-raw DIR` | Save each model's raw output to a directory |
