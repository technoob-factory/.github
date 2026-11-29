import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))
import factory_runner as fr  # noqa: E402


class FactoryRunnerTest(unittest.TestCase):
    def test_no_deprecated_models_or_auto_merge(self) -> None:
        src = (ROOT / "runner" / "factory_runner.py").read_text(encoding="utf-8")
        for forbidden in ("gemini-4-argon", "gemini-3.8-flash", "gpt-oss-120b", "claude-opus-4-6", "claude-sonnet-4-6"):
            self.assertNotIn(forbidden, src)
        self.assertNotIn('"pr", "merge"', src)

    def test_discover_routes_roles_and_filtering(self) -> None:
        with (
            mock.patch.object(fr, "ensure_agy_fresh"),
            mock.patch.object(fr, "_has_codex_auth", return_value=True),
            mock.patch.object(fr, "_has_claude_auth", return_value=True),
            mock.patch.object(fr, "_has_agy_auth", return_value=True),
            mock.patch.object(
                fr,
                "fetch_agy_model_ids",
                return_value={"gemini-4-hydrogen-high", "gemini-4-neon-high", "gemini-4-carbon-high", "claude-opus-5-5-high"},
            ),
        ):
            impl = fr.discover_routes("implement", escalate=False)
            self.assertEqual(impl[0]["id"], "agy-hydrogen")
            self.assertNotIn("agy-sonnet", [r["id"] for r in impl])

            esc = fr.discover_routes("implement", escalate=True)
            self.assertEqual(esc[0]["tier"], "flagship")

            rev = fr.discover_routes("review")
            self.assertTrue(all(r["tier"] == "flagship" for r in rev))
            self.assertIn("agy-neon", [r["id"] for r in rev])
            self.assertNotIn("agy-hydrogen", [r["id"] for r in rev])

    def test_same_vendor_tier_fallback_requires_flagship_higher_level(self) -> None:
        flagships = [
            {"id": "agy-neon", "cli": "agy", "model": "gemini-4-neon-high", "vendor": "google", "tier": "flagship", "effort": "high"},
            {"id": "agy-carbon", "cli": "agy", "model": "gemini-4-carbon-high", "vendor": "google", "tier": "flagship", "effort": "high"},
            {"id": "codex-high", "cli": "codex", "model": "gpt-6.1-sol", "vendor": "openai", "tier": "flagship", "effort": "high"},
        ]
        cross, same = fr.select_proof_routes(flagships, "google", "gemini-4-hydrogen-high", "high")
        self.assertEqual([r["id"] for r in cross], ["codex-high"])
        self.assertEqual([r["id"] for r in same], ["agy-neon", "agy-carbon"])

        # Same flagship model must not self-review
        cross2, same2 = fr.select_proof_routes(flagships, "google", "gemini-4-neon-high", "high")
        self.assertEqual([r["id"] for r in same2], ["agy-carbon"])

        # Codex medium -> codex high allowed as tier fallback
        cross3, same3 = fr.select_proof_routes(flagships, "openai", "gpt-6.1-sol", "medium")
        self.assertEqual([r["id"] for r in same3], ["codex-high"])

    def test_load_workflow_md_parses_new_frontmatter_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "factory.md").write_text(
                "---\nemoji: 🏭\nname: Factory Build\ndraft: true\nmax_proof_repairs: 2\n"
                "oracle: iris\nrole: web\nred_cmd: \"pnpm test:unit\"\ntoolchains:\n  - pnpm\n---\n\n# Body\nDo work\n---\nSection 2\n",
                encoding="utf-8",
            )
            cfg, body = fr.load_workflow_md(Path(tmp), "factory.md")
            self.assertEqual(cfg["oracle"], "iris")
            self.assertIs(cfg["draft"], True)
            self.assertEqual(cfg["max_proof_repairs"], 2)
            self.assertEqual(cfg["toolchains"], ["pnpm"])
            self.assertIn("Section 2", body)

    def test_activate_slash_commands_and_sync_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            out = Path(tmp) / "out"
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / ".github" / "workflows" / "factory.md").write_text(
                "---\noracle: atlas\nrole: ops\nred_cmd: make test\n---\n\n# Build\n", encoding="utf-8"
            )
            ev_path = Path(tmp) / "event.json"
            ev_path.write_text(
                json.dumps({
                    "comment": {"id": 99, "body": "/plan focus on scripts/", "user": {"login": "wasawatp"}},
                    "issue": {"number": 7},
                }),
                encoding="utf-8",
            )

            def fake_gh(*args, input_text=None):
                if args[:2] == ("issue", "view"):
                    return json.dumps({"number": 7, "title": "Add quickstart", "body": "Hi @wasawaz", "state": "OPEN", "labels": []})
                return ""

            with (
                mock.patch.object(fr, "gh", side_effect=fake_gh),
                mock.patch.dict(os.environ, {"GH_REPO": "technoob-factory/factory-ops", "GITHUB_EVENT_NAME": "issue_comment", "GITHUB_EVENT_PATH": str(ev_path), "GITHUB_OUTPUT": str(Path(tmp) / "gh_out")}),
            ):
                rc = fr.cmd_activate(mock.Mock(repo_dir=str(repo), out_dir=str(out), event_name="issue_comment", issue_number="", draft="false"))
                self.assertEqual(rc, 0)
                mission = json.loads((out / "mission.json").read_text(encoding="utf-8"))
                self.assertEqual(mission["mode"], "plan")
                self.assertEqual(mission["issue_number"], 7)
                self.assertEqual(mission["comment_text"], "focus on scripts/")
                self.assertIn("`@wasawaz`", mission["issue"]["body"])

            # sync-merge event
            ev_path.write_text(
                json.dumps({"action": "closed", "pull_request": {"number": 5, "merged": True, "head": {"ref": "factory/issue-7"}}}),
                encoding="utf-8",
            )
            out_sync = Path(tmp) / "out-sync"
            with mock.patch.dict(os.environ, {"GH_REPO": "technoob-factory/factory-ops", "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(ev_path)}):
                rc2 = fr.cmd_activate(mock.Mock(repo_dir=str(repo), out_dir=str(out_sync), event_name="pull_request", issue_number="", draft="false"))
                self.assertEqual(rc2, 0)
                msync = json.loads((out_sync / "mission.json").read_text(encoding="utf-8"))
                self.assertEqual(msync["mode"], "sync-merge")
                self.assertEqual(msync["pr_number"], 5)

    def test_safe_outputs_promotes_ready_without_merging_and_caps_repair_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            in_dir, raw_dir = Path(tmp) / "in", Path(tmp) / "raw"
            in_dir.mkdir()
            raw_dir.mkdir()
            sha = "a" * 40
            meta = {
                "mode": "build",
                "issue_number": 9,
                "issue_title": "Test PR Ready",
                "pr_number": 10,
                "pr_url": "https://github.com/o/r/pull/10",
                "cand_head": sha,
                "oracle": "atlas",
                "builder_model": "gemini-4-hydrogen-high",
                "builder_vendor": "google",
                "builder_tier": "executor",
                "proof_repairs": 0,
                "max_proof_repairs": 2,
                "want_draft": False,
                "hide_older_comments": False,
            }
            (in_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            (raw_dir / "status.txt").write_text("ok", encoding="utf-8")
            (raw_dir / "proof-engine.json").write_text(
                json.dumps({"proof_model": "gemini-4-neon-high", "proof_vendor": "google-tier-fallback", "raw_vendor": "google", "same_vendor_fallback": True}),
                encoding="utf-8",
            )
            (raw_dir / "answer.txt").write_text(json.dumps({"verdict": "PASS", "summary": "All good", "findings": []}), encoding="utf-8")

            gh_calls = []

            def fake_gh(*args, input_text=None):
                gh_calls.append((args, input_text))
                if args[:2] == ("pr", "view"):
                    return json.dumps({"title": "[Draft] feat: mission #9", "body": "", "isDraft": False, "comments": []})
                if args[:2] == ("api", f"repos/o/r/commits/{sha}/check-runs?check_name=verify&filter=latest"):
                    return json.dumps({"check_runs": [{"head_sha": sha, "status": "completed", "conclusion": "success"}]})
                return ""

            with (
                mock.patch.object(fr, "assert_clean_runner"),
                mock.patch.object(fr, "post_ingest"),
                mock.patch.object(fr, "gh", side_effect=fake_gh),
                mock.patch.dict(os.environ, {"GH_REPO": "o/r", "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary.md")}),
            ):
                rc = fr.cmd_safe_outputs(mock.Mock(mode="build", in_dir=str(in_dir), raw_dir=str(raw_dir), issue_number="9", pr_number="10"))
                self.assertEqual(rc, 0)
                self.assertFalse(any(c[0][:2] == ("pr", "merge") for c in gh_calls))
                comment_bodies = [c[1] for c in gh_calls if c[0][:2] == ("pr", "comment") and c[1]]
                self.assertTrue(any("Same-Vendor Quota Fallback" in b for b in comment_bodies))
                edit_calls = [c[0] for c in gh_calls if c[0][:2] == ("pr", "edit")]
                self.assertTrue(any("--title" in a and "feat: mission #9" in a for a in edit_calls))

            # FAIL at repair 0 (<2) dispatches workflow_run; at repair 2 stops in Draft
            (raw_dir / "answer.txt").write_text(json.dumps({"verdict": "FAIL", "summary": "Bug", "findings": []}), encoding="utf-8")
            gh_calls.clear()
            with mock.patch.object(fr, "assert_clean_runner"), mock.patch.object(fr, "post_ingest"), mock.patch.object(fr, "gh", side_effect=fake_gh), mock.patch.dict(os.environ, {"GH_REPO": "o/r"}):
                fr.cmd_safe_outputs(mock.Mock(mode="build", in_dir=str(in_dir), raw_dir=str(raw_dir), issue_number="9", pr_number="10"))
                self.assertTrue(any(c[0][:3] == ("workflow", "run", "factory.yml") for c in gh_calls))

            meta["proof_repairs"] = 2
            (in_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            gh_calls.clear()
            with mock.patch.object(fr, "assert_clean_runner"), mock.patch.object(fr, "post_ingest"), mock.patch.object(fr, "gh", side_effect=fake_gh), mock.patch.dict(os.environ, {"GH_REPO": "o/r"}):
                fr.cmd_safe_outputs(mock.Mock(mode="build", in_dir=str(in_dir), raw_dir=str(raw_dir), issue_number="9", pr_number="10"))
                self.assertFalse(any(c[0][:3] == ("workflow", "run", "factory.yml") for c in gh_calls))

    def test_build_blind_proof_prompt_includes_context_without_checkout(self) -> None:
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            cap = Path(tmp) / "cap"
            (repo / ".github" / "workflows").mkdir(parents=True)
            cap.mkdir()
            (repo / "README.md").write_text("# App\n", encoding="utf-8")
            (repo / ".github" / "workflows" / "plan.md").write_text("---\ncommand: plan\n---\n# Plan\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

            (repo / "README.md").write_text("# App\nSee [plan](.github/workflows/plan.md)\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "docs"], cwd=repo, check=True)
            cand_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

            (cap / "capture-manifest.json").write_text('{"status":"passed"}', encoding="utf-8")
            (cap / "unittest.log").write_text("Ran 21 tests - OK", encoding="utf-8")

            prompt = fr.build_blind_proof_prompt(
                repo_dir=repo,
                meta={"issue_title": "Docs update", "slice_specs": ""},
                issue_num=6,
                issue_body="Document `.github/workflows/plan.md` in README.md",
                base_sha=base_sha,
                test_commit=base_sha,
                cand_head=cand_head,
                test_dir="tests",
                protected_paths=[".github/"],
                verify_log="21 tests OK",
                capture_dir=cap,
            )
            self.assertIn("Document `.github/workflows/plan.md` in README.md", prompt)
            self.assertIn("Clean-Runner Verification Receipt", prompt)
            self.assertIn("21 tests OK", prompt)
            self.assertIn("Repository Tracked Files", prompt)
            self.assertIn("## Referenced File `.github/workflows/plan.md`", prompt)
            self.assertIn("## Capture Log `unittest.log` (tail)", prompt)

    def test_update_ref_bundles_even_when_branch_checked_out_in_main_worktree(self) -> None:
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            wt = Path(tmp) / "wt"
            repo.mkdir()
            (repo / "README.md").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", "-b", "factory/issue-6"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=repo, check=True)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

            subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt), base_sha], check=True)
            (wt / "README.md").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "v2"], check=True)
            cand_head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

            fr.git(wt, "update-ref", "refs/heads/factory/issue-6", cand_head)
            bundle = Path(tmp) / "candidate.bundle"
            fr.git(wt, "bundle", "create", str(bundle), "refs/heads/factory/issue-6", f"^{base_sha}")
            self.assertTrue(bundle.is_file())

    def test_sanitize_and_redact_secrets(self) -> None:
        dirty = "Hi @wasawaz check `@ok` <script>alert(1)</script> <!-- hidden -->!"
        clean = fr.sanitize_text(dirty)
        self.assertIn("`@wasawaz`", clean)
        self.assertIn("`@ok`", clean)
        self.assertNotIn("<script>", clean)
        self.assertNotIn("hidden", clean)

        with mock.patch.dict(os.environ, {"MISSION_INGEST_TOKEN": "supersecret999"}):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "log.txt"
                p.write_text("Authorization: Bearer abcdefghijklmnop1234 ghp_1234567890abcdefghij123456 supersecret999", encoding="utf-8")
                changed = fr.redact_directory(Path(tmp))
                self.assertEqual(changed, 1)
                txt = p.read_text(encoding="utf-8")
                self.assertNotIn("abcdefghijklmnop1234", txt)
                self.assertNotIn("ghp_1234567890", txt)
                self.assertNotIn("supersecret999", txt)

    def test_free_plan_draft_pr_fallback(self) -> None:
        calls = []

        def fake_gh(*args, input_text=None):
            calls.append(args)
            if args[:2] == ("pr", "create") and "--draft" in args:
                raise RuntimeError("pull_request_draft is not supported on private repositories under Free plan")
            if args[:2] == ("pr", "list"):
                return json.dumps([{"number": 12, "url": "https://github.com/o/r/pull/12"}])
            if args[:2] == ("pr", "ready"):
                raise RuntimeError("API call failed: GraphQL: Resource not accessible by integration (markPullRequestReadyForReview)")
            return ""

        with mock.patch.object(fr, "gh", side_effect=fake_gh):
            # Default want_draft=False uses [WIP] without --draft
            pr_num, _, native_draft = fr.ensure_pr_wip("o/r", None, "factory/issue-7", "feat: test", "body", want_draft=False)
            self.assertEqual(pr_num, 12)
            self.assertFalse(native_draft)
            self.assertNotIn("--draft", calls[0])
            idx0 = calls[0].index("--title")
            self.assertEqual(calls[0][idx0 + 1], "[WIP] feat: test")

            # Explicit want_draft=True tries --draft then falls back to [Draft]
            calls.clear()
            pr_num2, _, native_draft2 = fr.ensure_pr_wip("o/r", None, "factory/issue-7", "feat: test", "body", want_draft=True)
            self.assertEqual(pr_num2, 12)
            self.assertFalse(native_draft2)
            self.assertIn("--draft", calls[0])
            idx1 = calls[1].index("--title")
            self.assertEqual(calls[1][idx1 + 1], "[Draft] feat: test")

            # _promote_pr_ready does not crash if GraphQL markPullRequestReadyForReview returns integration error
            calls.clear()
            fr._promote_pr_ready("o/r", 12, "[WIP] feat: test", True)
            edit_calls = [c for c in calls if c[:2] == ("pr", "edit")]
            self.assertTrue(any("--title" in c and "feat: test" in c for c in edit_calls))
            self.assertTrue(any("--remove-label" in c and "draft" in c for c in edit_calls))


if __name__ == "__main__":
    unittest.main()
