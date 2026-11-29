# technoob-factory/.github

Centralized `gh-aw`-style GitHub Agentic Workflow (`factory.yml`) and zero-`.sh` Python 3.12 stdlib runner (`runner/factory_runner.py`) for all `technoob-factory` repositories on K8s ARC OAuth runners.

Caller repositories only maintain Markdown workflows + a thin trigger wrapper:
- `.github/workflows/plan.md` — `/plan` read-only Issue planner
- `.github/workflows/factory.md` — Issue-to-PR build config + instructions (`oracle`, `role`, `auto_mode`, `red_cmd`, `max_proof_repairs`, `draft`, `toolchains`, `protected_paths`)
- `.github/workflows/fix.md` — `/fix` PR iterative fixer
- `.github/workflows/factory.yml` — ~50-line trigger wrapper calling `technoob-factory/.github/.github/workflows/factory.yml@main`

## `auto_mode` Switch (`factory.md`, Labels, Slash Commands, & Dispatch)

| Switch | `factory.md` | Issue Label | Slash / Dispatch | Behavior |
| --- | --- | --- | --- | --- |
| **`full`** | `auto_mode: full` | `factory:auto` / `factory:run` | `/auto` / `mode=full` | **Auto Plan → Auto Build → Blind Proof → Auto Fix** (posts `## 🧠 Implementation Plan` on Issue, builds from it, verifies & loops Proof up to `max_proof_repairs`, stops at Ready PR awaiting human Merge) |
| **`plan-only`** | `auto_mode: plan-only` | `factory:plan` | `/plan` / `mode=plan-only` | Runs read-only **Auto Plan**, posts plan on Issue, and pauses until human comments `/build` (which reuses the posted plan) |
| **`build-only`** | `auto_mode: build-only` | `factory:build` | `/build` / `mode=build-only` | Skips planning and runs **Auto Build → Blind Proof → Auto Fix** (automatically reuses an existing `<!-- factory-plan-comment -->` if present) |
| **`manual`** | `auto_mode: manual` | `no-agent` | — | Issue opens idle until triggered via `/plan`, `/build`, `/auto`, label, or `workflow_dispatch` |

## Execution Flow (`activate -> agent -> verify-and-open-pr -> blind-proof -> safe-outputs`)
1. **`activate` (`factory-k8s-clean-runner`)**: Resolves `issues`, `/plan`, `/build`, `/auto`, `/fix`, `workflow_dispatch`, or `pull_request` merge sync; reacts with `👀`; extracts any existing plan comment; sanitizes untrusted text.
2. **`agent` (`factory-k8s-agent-runner`)**: Optionally runs read-only Flagship `Auto Plan`, then runs active CLI routes (`agy-hydrogen`, `agy-sonnet`, `codex-med`, `claude-sonnet`, escalating to Flagships `codex-high`, `claude-opus`, `agy-opus`, `gemini-4-neon-high`, `gemini-4-carbon-high`), redacts secrets (`if: always()`), and emits `aw.patch`, `prompt.txt`, `agent_output.json`.
3. **`verify-and-open-pr` (`factory-k8s-clean-runner`)**: Posts `auto-plan.md` to the Issue (when generated), runs Clean RED -> GREEN verification, opens/updates PR as WIP or Draft.
4. **`blind-proof` (`factory-k8s-agent-runner`)**: Zero-checkout Flagship review (Cross-Vendor first, Same-Vendor Tier Fallback only if all cross-vendor quotas are exhausted).
5. **`safe-outputs` (`factory-k8s-clean-runner`)**: Posts verdict/plan, triggers bounded repair loop (up to `max_proof_repairs` with `mode=build-only`), promotes verified PRs to Ready (`🎉`), and **always stops at an open PR waiting for human merge** (zero auto-merge). When a human merges the PR, `sync-merge` closes the linked Issue and updates Mission Board.
