# technoob-factory/.github

Centralized GitHub Agentic Workflow (`factory.yml`) and zero-boilerplate Python 3.12 stdlib runner (`runner/factory_runner.py`) for all `technoob-factory` repositories.

Caller repositories only need:
- `.github/workflows/factory.md` — concise Markdown prompt + frontmatter config (`oracle`, `role`, `test_dir`, `red_cmd`, `toolchains`, `protected_paths`)
- `.github/workflows/factory.yml` — ~30-line trigger wrapper calling `technoob-factory/.github/.github/workflows/factory.yml@main`

The runner automatically handles:
1. **Issue-to-PR Build & Capture** on `factory-k8s-agent-runner` with multi-vendor quota waterfall (`codex` -> `claude` -> `agy-opus` -> `agy-argon`), plus automatic `factory:queued` deferral and hourly schedule drain when all quotas are temporarily exhausted.
2. **Clean Verification & PR Opening** on `factory-k8s-clean-runner` (zero OAuth credentials; verifies RED -> GREEN and protected paths).
3. **Cross-Vendor Blind Proof** with builder vendor credentials scrubbed and sanitized diff/test context only.
4. **Auto-Merge** on `factory-k8s-clean-runner` once Blind Proof is `PASS`, CI `verify` is `SUCCESS`, and `closingIssuesReferences >= 1`, followed by Mission Board ingest (`stage=merge, status=merged`).
