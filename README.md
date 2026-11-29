# technoob-factory/.github

Centralized `gh-aw`-style GitHub Agentic Workflow (`factory.yml`) and zero-`.sh` Python 3.12 stdlib runner (`runner/factory_runner.py`) for all `technoob-factory` repositories on K8s ARC OAuth runners.

Caller repositories only maintain Markdown workflows + a thin trigger wrapper:
- `.github/workflows/plan.md` — `/plan` read-only Issue planner
- `.github/workflows/factory.md` — Issue-to-PR build config + instructions (`oracle`, `role`, `red_cmd`, `max_proof_repairs`, `draft`, `toolchains`, `protected_paths`)
- `.github/workflows/fix.md` — `/fix` PR iterative fixer
- `.github/workflows/factory.yml` — ~45-line trigger wrapper calling `technoob-factory/.github/.github/workflows/factory.yml@main`

## Execution Flow (`activate -> agent -> verify-and-open-pr -> blind-proof -> safe-outputs`)
1. **`activate` (`factory-k8s-clean-runner`)**: Resolves `issues`, `/plan`, `/build`, `/fix`, or `pull_request` merge sync; reacts with `👀`; sanitizes untrusted text.
2. **`agent` (`factory-k8s-agent-runner`)**: Runs active CLI routes (`agy-hydrogen`, `agy-sonnet`, `codex-med`, `claude-sonnet`, escalating to Flagships `codex-high`, `claude-opus`, `agy-opus`, `gemini-4-neon-high`, `gemini-4-carbon-high`), redacts secrets (`if: always()`), and emits `aw.patch`, `prompt.txt`, `agent_output.json`.
3. **`verify-and-open-pr` (`factory-k8s-clean-runner`)**: Clean RED -> GREEN verification; opens PR as Draft (`[Draft]` + `draft` label on Free private repos).
4. **`blind-proof` (`factory-k8s-agent-runner`)**: Zero-checkout Flagship review (Cross-Vendor first, Same-Vendor Tier Fallback only if all cross-vendor quotas are exhausted).
5. **`safe-outputs` (`factory-k8s-clean-runner`)**: Posts verdict/plan, triggers bounded repair loop (up to `max_proof_repairs`), promotes verified PRs to Ready (`🎉`), and **always stops at an open PR waiting for human merge** (zero auto-merge). When a human merges the PR, `sync-merge` closes the linked Issue and updates Mission Board.
