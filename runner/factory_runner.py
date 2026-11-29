#!/usr/bin/env python3
"""Centralized zero-.sh Dark Factory runner for technoob-factory (Python 3.12 stdlib only).

Subcommands:
  build             Coordinator + Implementer + Capture on factory-k8s-agent-runner (no GH_TOKEN in agent envs)
  verify-and-open-pr Clean RED->GREEN verification, PR open/update, CI dispatch, Blind Proof prompt prep
  blind-proof       Zero-checkout Cross-Vendor Blind Proof on factory-k8s-agent-runner
  publish-and-merge Verdict comment, CI verify wait, closingIssuesReferences check, squash merge, Mission ingest
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

QUOTA_RE = re.compile(
    r"(?i)(usage limit|weekly limit|rate[ -]?limit|too many requests|\b429\b|"
    r"try again at|resets\s+\d|sign-in can end|hit your .*limit|quota exhausted)"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
FILE_LINE_RE = re.compile(r"^[^\s:][^:]*:\d+(?:[-:]\d+)?$")
SCENARIO_SPECS_RE = re.compile(r"(?:SVC|SCR)-\d{3}")
VERDICTS = {"PASS", "FAIL", "PARTIAL"}
PROMPT_CHAR_LIMIT = 350_000


def ensure_make() -> None:
    """Provide a Python GNU-Make shim when `make` is absent in lab-arc-runner."""
    if shutil.which("make"):
        return
    bin_dir = Path("/tmp/factory-bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    make_path = bin_dir / "make"
    make_path.write_text(
        '''#!/usr/bin/env python3
import os, re, subprocess, sys
from pathlib import Path

args = [a for a in sys.argv[1:] if not a.startswith("-")]
overrides, targets = {}, []
for a in args:
    if "=" in a:
        k, v = a.split("=", 1)
        overrides[k] = v
    else:
        targets.append(a)

mf = Path("Makefile")
if not mf.is_file():
    sys.exit("make-shim: No Makefile found in " + os.getcwd())

vars_map = dict(os.environ)
rules = {}
default_goal = "verify"
lines = mf.read_text(encoding="utf-8").splitlines()
i, cur_target = 0, None
while i < len(lines):
    ln = lines[i]
    while ln.endswith("\\\\") and i + 1 < len(lines):
        i += 1
        ln = ln[:-1] + " " + lines[i].lstrip()
    i += 1
    if not ln.strip() or ln.lstrip().startswith("#"):
        continue
    if ln.startswith("\\t") and cur_target:
        rules[cur_target][1].append(ln[1:])
        continue
    cur_target = None
    m_def = re.match(r"^\\.DEFAULT_GOAL\\s*:?=\\s*(\\S+)", ln)
    if m_def:
        default_goal = m_def.group(1)
        continue
    if ln.startswith("."):
        continue
    m_var = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\\s*(\\?=|:=|=)\\s*(.*)$", ln)
    if m_var:
        k, op, val = m_var.group(1), m_var.group(2), m_var.group(3).strip()
        if op == "?=" and k in vars_map:
            continue
        m_sh = re.match(r"^\\$\\(shell\\s+(.*)\\)$", val)
        if m_sh:
            val = subprocess.run(["/bin/bash", "-c", m_sh.group(1)], capture_output=True, text=True).stdout.strip()
        vars_map[k] = val
        continue
    m_rule = re.match(r"^([A-Za-z0-9_.-]+)\\s*:\\s*(.*)$", ln)
    if m_rule:
        cur_target = m_rule.group(1)
        rules[cur_target] = ([d for d in m_rule.group(2).split() if d], [])

vars_map.update(overrides)

def expand(cmd: str) -> str:
    cmd = cmd.replace("$$", "\\x00")
    cmd = re.sub(r"\\$\\(([A-Za-z_][A-Za-z0-9_]*)\\)", lambda m: vars_map.get(m.group(1), ""), cmd)
    return cmd.replace("\\x00", "$")

visited = set()
def run_target(t: str) -> None:
    if t in visited:
        return
    if t not in rules:
        sys.exit(f"make-shim: *** No rule to make target '{t}'. Stop.")
    deps, cmds = rules[t]
    for d in deps:
        run_target(d)
    for raw in cmds:
        quiet = raw.lstrip().startswith("@")
        cmd = expand(raw.lstrip()[1:] if quiet else raw)
        if not quiet:
            print(cmd, flush=True)
        rc = subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", cmd], env={**os.environ, **vars_map}).returncode
        if rc != 0:
            sys.exit(rc)
    visited.add(t)

for t in (targets or [default_goal]):
    run_target(t)
''',
        encoding="utf-8",
    )
    make_path.chmod(0o755)
    os.environ["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"


def write_outputs(data: dict[str, object]) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if not out_file:
        return
    with open(out_file, "a", encoding="utf-8") as fh:
        for k, v in data.items():
            s = str(v).replace("\n", " ").strip()
            fh.write(f"{k}={s}\n")


def parse_scalar(val: str) -> object:
    val = val.strip()
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [str(parse_scalar(part)).strip() for part in inner.split(",") if part.strip()]
    return val


def load_factory_md(repo_dir: Path) -> tuple[dict[str, object], str]:
    defaults: dict[str, object] = {
        "oracle": "atlas",
        "role": "ops",
        "test_dir": "tests",
        "red_cmd": "make test",
        "capture_in_build": True,
        "toolchains": [],
        "protected_paths": [".github/", "AGENTS.md", "CONTEXT.md", "Makefile", "docs/specs/"],
    }
    md_path = repo_dir / ".github" / "workflows" / "factory.md"
    if not md_path.is_file():
        return defaults, ""
    text = md_path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return defaults, text
    parts = text.split("\n---", 2)
    if len(parts) < 3:
        return defaults, text
    fm_lines = parts[0].splitlines()[1:]
    body = parts[2].split("\n", 1)[1] if "\n" in parts[2] else ""
    cfg = dict(defaults)
    current_list_key: str | None = None
    for raw in fm_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            lst = cfg.setdefault(current_list_key, [])
            if isinstance(lst, list):
                lst.append(str(parse_scalar(stripped[2:])))
            continue
        if ":" in raw and not raw.startswith(" "):
            k, rest = raw.split(":", 1)
            key = k.strip()
            val = rest.strip()
            if val == "":
                cfg[key] = []
                current_list_key = key
            else:
                cfg[key] = parse_scalar(val)
                current_list_key = None
    return cfg, body


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, check=check, capture_output=True, text=True)


def gh(*args: str, input_text: str | None = None) -> str:
    res = subprocess.run(["gh", *args], input=input_text, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed ({res.returncode}): {res.stderr.strip()}")
    return res.stdout


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True)


def post_ingest(
    *,
    repo: str,
    issue_number: int,
    issue_title: str,
    oracle: str,
    stage: str,
    status: str,
    head_sha: str,
    builder_model: str,
    builder_vendor: str,
    pr_url: str | None = None,
    proof_verdict: str | None = None,
    proof_model: str | None = None,
    proof_vendor: str | None = None,
    findings: list[dict[str, str]] | None = None,
    evidence_manifest: Path | None = None,
    evidence_url: str | None = None,
) -> None:
    base = os.environ.get("MISSION_INGEST_URL", "").strip()
    token = os.environ.get("MISSION_INGEST_TOKEN", "").strip()
    if not base or not token:
        print("::notice::ingest skipped: MISSION_INGEST_URL / MISSION_INGEST_TOKEN not configured")
        return
    if not SHA_RE.match(head_sha):
        print(f"::warning::ingest skipped: invalid head_sha {head_sha!r}")
        return
    clip = lambda s, n: (s.strip() or "-") if len(s.strip() or "-") <= n else (s.strip()[: n - 1] + "…")
    payload: dict[str, object] = {
        "repo": repo,
        "issue_number": issue_number,
        "issue_title": clip(issue_title, 300),
        "oracle": oracle if oracle in ("iris", "atlas", "apollo") else "atlas",
        "stage": stage,
        "status": status,
        "head_sha": head_sha,
        "builder_model": clip(builder_model, 100),
        "builder_vendor": clip(builder_vendor.lower(), 40),
    }
    if pr_url:
        payload["pr_url"] = pr_url
    if proof_verdict:
        payload["proof_verdict"] = proof_verdict
    if proof_model:
        payload["proof_model"] = clip(proof_model, 100)
    if proof_vendor:
        payload["proof_vendor"] = clip(proof_vendor.lower(), 40)
    if findings:
        payload["findings"] = [
            {
                "severity": clip(str(f.get("severity", "info")), 20),
                "file_line": str(f.get("file_line", "-:0")).strip()[:300]
                if FILE_LINE_RE.match(str(f.get("file_line", "")).strip())
                else "-:0",
                "message": clip(str(f.get("message", "-")), 2000),
            }
            for f in findings[:200]
        ]
    if evidence_manifest and evidence_url and evidence_manifest.is_file():
        manifest = json.loads(evidence_manifest.read_text(encoding="utf-8"))
        items = manifest.get("items") or []
        if items:
            payload["evidence"] = [
                {
                    "kind": item["kind"],
                    "label": clip(str(item.get("label", item["kind"])), 120),
                    "url": evidence_url,
                    "captured_sha": head_sha,
                }
                for item in items[:100]
            ]
    req = urllib.request.Request(
        base.rstrip("/") + "/api/v1/missions/events",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "technoob-factory-runner/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            print(f"ingest: {stage}/{status} HTTP {resp.status}")
    except (urllib.error.URLError, TimeoutError) as exc:
        detail = exc.read().decode(errors="replace")[:400] if isinstance(exc, urllib.error.HTTPError) else str(exc)
        print(f"::warning::ingest {stage}/{status} failed: {detail}")


def discover_agy_models(env: dict[str, str]) -> tuple[str, str]:
    opus, argon = "claude-opus-5-5-high", "gemini-4-argon-high"
    if not shutil.which("agy"):
        return opus, argon
    try:
        res = subprocess.run(["agy", "models"], env=env, capture_output=True, text=True, timeout=20)
        ids = [line.split()[0].strip() for line in res.stdout.splitlines() if line.strip() and not line.lstrip().startswith("Fetching")]
        if opus not in ids:
            for candidate in ids:
                if candidate.startswith("claude-opus-") and candidate.endswith("-high"):
                    opus = candidate
                    break
        if argon not in ids:
            for candidate in ids:
                if candidate.startswith("gemini-4-") and candidate.endswith("-high"):
                    argon = candidate
                    break
    except Exception:
        pass
    return opus, argon


def discover_routes(allow_agy_for_write: bool = True) -> list[dict[str, str]]:
    """Return available (route_id, model, vendor) routes in priority order."""
    routes: list[dict[str, str]] = []
    if Path("/home/runner/.codex/auth.json").is_file() or os.environ.get("OPENAI_API_KEY"):
        routes.append({"id": "codex", "model": "gpt-6.1-sol", "vendor": "openai"})
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY"):
        routes.append({"id": "claude", "model": "claude-opus-5-5", "vendor": "anthropic"})
    has_agy_tok = (
        Path("/home/runner/.gemini/antigravity-cli/antigravity-oauth-token").is_file()
        or Path("/home/runner/.gemini/jetski-standalone-oauth-token").is_file()
        or bool(os.environ.get("GEMINI_API_KEY"))
    )
    if shutil.which("agy") and has_agy_tok and allow_agy_for_write:
        agy_env = dict(os.environ, GEMINI_CLI_HOME="/home/runner", GOOGLE_GENAI_USE_GCA="true")
        opus_m, argon_m = discover_agy_models(agy_env)
        routes.append({"id": "agy-opus", "model": opus_m, "vendor": "anthropic"})
        routes.append({"id": "agy-argon", "model": argon_m, "vendor": "google"})
    elif Path("/home/runner/.gemini/oauth_creds.json").is_file() and shutil.which("gemini"):
        routes.append({"id": "gemini", "model": "gemini-4-argon-high", "vendor": "google"})
    return routes


def invoke_route(route: dict[str, str], prompt_text: str, work_dir: Path, readonly: bool, log_file: Path) -> tuple[int, str]:
    env = dict(os.environ)
    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        env.pop(k, None)
    rid = route["id"]
    if rid == "codex":
        for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            env.pop(k, None)
        mode_flag = "read-only" if readonly else "workspace-write"
        cmd = [
            "codex", "exec", "--skip-git-repo-check", "--disable", "apps", "--disable", "plugins",
            "-C", str(work_dir), "-s", mode_flag, "-m", route["model"], "-c", 'model_reasoning_effort="high"', "-",
        ]
        res = subprocess.run(cmd, cwd=str(work_dir), env=env, input=prompt_text, capture_output=True, text=True)
        out = res.stdout + "\n" + res.stderr
        log_file.write_text(out, encoding="utf-8")
        return res.returncode, out

    if rid == "claude":
        for k in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            env.pop(k, None)
        tools_arg = "" if readonly else "Read,Edit,Write,Grep,Glob,Bash"
        cmd = [
            "claude", "-p", "--model", route["model"], "--dangerously-skip-permissions", "--tools", tools_arg,
        ]
        res = subprocess.run(cmd, cwd=str(work_dir), env=env, input=prompt_text, capture_output=True, text=True)
        out = res.stdout + "\n" + res.stderr
        log_file.write_text(out, encoding="utf-8")
        return res.returncode, out

    if rid in ("agy-opus", "agy-argon"):
        for k in ("OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
            env.pop(k, None)
        env["GEMINI_CLI_HOME"] = "/home/runner"
        env["GOOGLE_GENAI_USE_GCA"] = "true"
        prompt_file = work_dir / ".factory-prompt.md"
        use_inline = readonly and len(prompt_text.encode("utf-8")) < 90_000
        if not use_inline:
            prompt_file.write_text(prompt_text, encoding="utf-8")
        try:
            if use_inline:
                instruction = prompt_text
            elif readonly:
                instruction = "Reply with ONLY the single requested JSON object and nothing else after reading .factory-prompt.md."
            else:
                instruction = "Read .factory-prompt.md in full and execute all instructions inside the current working directory. Do not leave .factory-prompt.md untracked or ask questions."
            cmd = ["agy"]
            if readonly:
                cmd.append("--sandbox")
            cmd.extend(["--dangerously-skip-permissions", "--disable-slash-commands", "--model", route["model"], f"--print={instruction}"])
            res = subprocess.run(cmd, cwd=str(work_dir), env=env, capture_output=True, text=True)
            out = res.stdout + "\n" + res.stderr
            log_file.write_text(out, encoding="utf-8")
            return res.returncode, out
        finally:
            prompt_file.unlink(missing_ok=True)

    # gemini CLI fallback
    env["GEMINI_CLI_HOME"] = "/home/runner"
    env["GOOGLE_GENAI_USE_GCA"] = "true"
    cmd = ["gemini", "-p"]
    if readonly:
        cmd.append("--sandbox")
    res = subprocess.run(cmd, cwd=str(work_dir), env=env, input=prompt_text, capture_output=True, text=True)
    out = res.stdout + "\n" + res.stderr
    log_file.write_text(out, encoding="utf-8")
    return res.returncode, out


def restore_guarded(wt: Path, ref: str, guarded_paths: list[str]) -> None:
    if git(wt, "rev-parse", "HEAD").stdout.strip() != ref:
        git(wt, "reset", "-q", ref)
    for raw in guarded_paths:
        p = raw.strip().rstrip("/")
        if not p:
            continue
        git(wt, "reset", "-q", ref, "--", p, check=False)
        exists_in_ref = git(wt, "cat-file", "-e", f"{ref}:{p}", check=False).returncode == 0
        if exists_in_ref:
            git(wt, "checkout", "-q", ref, "--", p)
        else:
            target = wt / p
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()
        git(wt, "clean", "-fdqx", "--", p, check=False)


def reset_wt(wt: Path, ref: str) -> None:
    git(wt, "reset", "--hard", "-q", ref)
    git(wt, "clean", "-fdqx")


def check_scenarios(specs: list[tuple[str, Path]], test_root: Path) -> list[str]:
    corpus = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in test_root.rglob("*") if p.is_file())
    missing: list[str] = []
    for sid, spec_path in specs:
        text = spec_path.read_text(encoding="utf-8")
        m = re.search(r"^##\s+Acceptance tests\b.*$", text, re.M)
        if not m:
            missing.append(f"{sid}: missing '## Acceptance tests'")
            continue
        rest = text[m.end():]
        nxt = re.search(r"^##\s+", rest, re.M)
        section = rest[:nxt.start()] if nxt else rest
        titles = [match.group(1).strip() for match in re.finditer(r"^(?:###\s+)?Scenario:\s*(.+)$", section, re.M)]
        for raw_title in titles:
            expected = raw_title if raw_title.startswith(f"{sid}: ") else f"{sid}: {raw_title}"
            pat = re.compile(rf'(?m)(?:(?P<q>["\']){re.escape(expected)}(?P=q)|^[ \t]*#[ \t]*{re.escape(expected)}[ \t]*$)')
            if not pat.search(corpus):
                missing.append(expected)
    return missing


def run_with_waterfall(
    routes: list[dict[str, str]],
    exhausted: set[str],
    prompt_text: str,
    wt: Path,
    checkpoint_ref: str | None,
    log_dir: Path,
    tag: str,
    readonly: bool = False,
) -> tuple[dict[str, str] | None, str]:
    for route in routes:
        rid = route["id"]
        if rid in exhausted:
            continue
        log_file = log_dir / f"{tag}-{rid}.log"
        print(f"factory: invoking {rid} ({route['model']}) for {tag}...", flush=True)
        rc, out = invoke_route(route, prompt_text, wt, readonly=readonly, log_file=log_file)
        if rc == 0 and not QUOTA_RE.search(out):
            return route, out
        if QUOTA_RE.search(out):
            print(f"factory: {rid} hit quota/auth limit ({tag}); falling back to next route", flush=True)
            exhausted.add(rid)
            if checkpoint_ref:
                reset_wt(wt, checkpoint_ref)
            continue
        # Non-quota non-zero: reset cleanly and try next route if available, else fail
        print(f"::warning::factory: {rid} exited {rc} on {tag}; trying fallback if available", flush=True)
        exhausted.add(rid)
        if checkpoint_ref:
            reset_wt(wt, checkpoint_ref)
    return None, "ALL_ROUTES_EXHAUSTED"


def cmd_build(args: argparse.Namespace) -> int:
    ensure_make()
    repo_dir = Path(args.repo_dir).resolve()
    out_dir = Path(args.out_dir).resolve()
    logs_dir = out_dir / "logs"
    capture_dir = out_dir / "capture-evidence"
    logs_dir.mkdir(parents=True, exist_ok=True)
    capture_dir.mkdir(parents=True, exist_ok=True)

    mission = json.loads(Path(args.mission_json).read_text(encoding="utf-8"))
    if mission.get("noop"):
        print(f"factory: noop ({mission.get('reason', 'nothing to run')})")
        write_outputs({"status": "noop", "issue_number": mission.get("issue_number", "")})
        return 0

    issue = mission["issue"]
    issue_num = int(issue["number"])
    issue_title = str(issue["title"])
    issue_body = str(issue.get("body") or "")
    base_sha = git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    cfg, md_body = load_factory_md(repo_dir)
    test_dir = str(cfg["test_dir"]).strip("/")
    red_cmd = str(cfg["red_cmd"])
    oracle = str(cfg["oracle"])
    protected_paths = [str(p) for p in (cfg.get("protected_paths") or [])]

    spec_ids = sorted(set(SCENARIO_SPECS_RE.findall(f"{issue_title}\n{issue_body}")))
    specs: list[tuple[str, Path]] = []
    for sid in spec_ids:
        matches = sorted((repo_dir / "docs" / "specs").glob(f"*/{sid}-*.md"))
        if matches:
            specs.append((sid, matches[0]))

    wt = Path("/tmp/wt")
    git(repo_dir, "worktree", "remove", "--force", str(wt), check=False)
    shutil.rmtree(wt, ignore_errors=True)
    git(repo_dir, "worktree", "add", "--detach", str(wt), base_sha)
    try:
        git(wt, "config", "user.name", "technoob-factory[bot]")
        git(wt, "config", "user.email", "factory-bot@users.noreply.github.com")
        git(wt, "config", "core.hooksPath", "/dev/null")

        routes = discover_routes(allow_agy_for_write=True)
        if not routes:
            print("::warning::No builder AI credentials configured on runner; queuing issue.")
            write_outputs({"status": "quota_queued", "issue_number": issue_num})
            return 0
        exhausted: set[str] = set()

        def context_block() -> str:
            parts = [
                f"## Mission\nRepository: {mission.get('repo', 'local')}. Worktree: {wt}. Issue #{issue_num}.\n",
                f"### Issue #{issue_num}: {issue_title}\n\n{issue_body}\n",
            ]
            for sid, sp in specs:
                parts.append(f"### Spec {sid} ({sp.relative_to(repo_dir)})\n\n{sp.read_text(encoding='utf-8')}\n")
            parts.append("### Protected paths (never modify)\n" + "\n".join(f"- `{p}`" for p in protected_paths))
            return "\n".join(parts)

        prior_meta = mission.get("prior_meta")
        proof_feedback = str(mission.get("proof_feedback") or "")
        proof_repairs = 0
        active_route: dict[str, str] | None = None

        if prior_meta:
            prior_test = str(prior_meta["test_commit"])
            prior_cand = str(prior_meta["cand_head"])
            proof_repairs = int(prior_meta.get("proof_repairs") or 0) + 1
            if proof_repairs > 1:
                raise SystemExit("::error::proof_fix_budget (1) exhausted")
            git(wt, "checkout", "-q", prior_test, "--", test_dir)
            git(wt, "add", "-A")
            if git(wt, "diff", "--cached", "--quiet", check=False).returncode != 0:
                git(wt, "commit", "-q", "-m", f"test({','.join(spec_ids) or 'mission'}): freeze acceptance tests for #{issue_num}")
            test_commit = git(wt, "rev-parse", "HEAD").stdout.strip()
            patch = git(wt, "diff", "--binary", prior_test, prior_cand, "--", ".", f":(exclude){test_dir}/").stdout
            if patch.strip():
                subprocess.run(["git", "-C", str(wt), "apply"], input=patch, check=True, text=True)
            restore_guarded(wt, test_commit, protected_paths + [f"{test_dir}/"])
        elif specs:
            # 1. Coordinator phase: freeze tests and verify RED (1 retry if validation misses scenarios/scope)
            coord_feedback = ""
            for c_attempt in range(2):
                extra = f"\n\nFix this validation error from your previous attempt (and write ONLY under `{test_dir}/`):\n{coord_feedback}" if coord_feedback else ""
                coord_prompt = (
                    f"{md_body}\n\n# Your role: COORDINATOR\n"
                    f"Write acceptance tests ONLY under `{test_dir}/` covering every `Scenario:` under `## Acceptance tests`.\n"
                    f"Include the exact `<SPEC-ID>: <Scenario title>` string in each test docstring or comment.\n"
                    f"Do NOT implement the feature or touch anything outside `{test_dir}/`.{extra}\n\n{context_block()}"
                )
                route, _ = run_with_waterfall(routes, exhausted, coord_prompt, wt, base_sha, logs_dir, f"coordinator-{c_attempt + 1}")
                if route is None:
                    write_outputs({"status": "quota_queued", "issue_number": issue_num})
                    return 0
                active_route = route
                restore_guarded(wt, base_sha, protected_paths)
                changed = [p for p in git(wt, "status", "--porcelain").stdout.splitlines() if p.strip()]
                outside = [p for p in changed if not p[3:].strip().startswith(f"{test_dir}/")]
                missing = check_scenarios(specs, wt / test_dir)
                if changed and not outside and not missing:
                    break
                coord_feedback = f"changed={len(changed)}, outside={outside}, missing_scenarios={missing}"
                reset_wt(wt, base_sha)
                if c_attempt == 1:
                    raise SystemExit(f"coordinator failed validation: {coord_feedback}")
            git(wt, "add", "-A")
            git(wt, "commit", "-q", "-m", f"test({','.join(spec_ids)}): freeze acceptance tests for #{issue_num}")
            test_commit = git(wt, "rev-parse", "HEAD").stdout.strip()
            run(["/bin/bash", "-euo", "pipefail", "-c", "make install"], cwd=wt)
            if subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", red_cmd], cwd=str(wt)).returncode == 0:
                raise SystemExit(f"RED preflight failed: `{red_cmd}` already passed at {test_commit}")
        else:
            test_commit = base_sha

        # 2. Implementer phase with up to 3 repair loops + quota waterfall
        verify_feedback = ""
        attempt = 0
        guarded = protected_paths + ([f"{test_dir}/"] if test_commit != base_sha else [])
        while True:
            impl_prompt_parts = [
                md_body,
                f"\n# Your role: IMPLEMENTER (attempt {attempt + 1})",
                f"Implement the requested changes cleanly and ensure `make verify` passes without modifying guarded paths.",
            ]
            if proof_repairs > 0 and proof_feedback:
                impl_prompt_parts.append(f"\n## Cross-Vendor Blind Proof Findings to Fix\n\n{proof_feedback}")
            if verify_feedback:
                impl_prompt_parts.append(f"\n## Previous `make verify` failure (tail)\n```\n{verify_feedback[-18000:]}\n```")
            impl_prompt_parts.append("\n" + context_block())
            impl_prompt = "\n".join(impl_prompt_parts)

            ordered_routes = ([active_route] + [r for r in routes if r != active_route]) if active_route else routes
            route, _ = run_with_waterfall(ordered_routes, exhausted, impl_prompt, wt, None, logs_dir, f"implementer-{attempt + 1}")
            if route is None:
                write_outputs({"status": "quota_queued", "issue_number": issue_num})
                return 0
            active_route = route
            restore_guarded(wt, test_commit, guarded)
            subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", "make install && make contract"], cwd=str(wt), check=False, capture_output=True, text=True)
            v_res = subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", "make verify"], cwd=str(wt), capture_output=True, text=True)
            (logs_dir / f"verify-{attempt + 1}.log").write_text(v_res.stdout + "\n" + v_res.stderr, encoding="utf-8")
            if v_res.returncode == 0:
                break
            verify_feedback = v_res.stdout + "\n" + v_res.stderr
            attempt += 1
            if attempt > 3:
                raise SystemExit(f"make verify failed after {attempt} attempts")

        git(wt, "add", "-A")
        if git(wt, "diff", "--cached", "--quiet", check=False).returncode == 0:
            raise SystemExit("implementer produced no repository changes")
        git(wt, "commit", "-q", "-m", f"feat({','.join(spec_ids) or 'mission'}): implement #{issue_num} (builder {active_route['model']})")
        cand_head = git(wt, "rev-parse", "HEAD").stdout.strip()

        capture_status = "delegated"
        if cfg.get("capture_in_build") and (wt / "scripts" / "capture.sh").is_file():
            env = dict(os.environ, CAPTURE_OUT=str(capture_dir))
            run(["/bin/bash", "scripts/capture.sh"], cwd=wt, env=env)
            capture_status = "captured"
        if git(wt, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise SystemExit("capture modified tracked files")

        branch = f"factory/issue-{issue_num}"
        git(wt, "branch", "-f", branch, cand_head)
        git(wt, "bundle", "create", str(out_dir / "candidate.bundle"), f"refs/heads/{branch}", f"^{base_sha}")

        meta = {
            "repo": mission.get("repo", ""),
            "issue_number": issue_num,
            "issue_title": issue_title,
            "oracle": oracle,
            "slice_specs": ",".join(spec_ids),
            "branch": branch,
            "builder_engine": active_route["id"],
            "builder_model": active_route["model"],
            "builder_vendor": active_route["vendor"],
            "base_sha": base_sha,
            "test_commit": test_commit,
            "cand_head": cand_head,
            "verify_repairs": attempt,
            "proof_repairs": proof_repairs,
            "capture": capture_status,
            "build_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        }
        (out_dir / "build-meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        write_outputs({
            "status": "built",
            "issue_number": issue_num,
            "cand_head": cand_head,
            "builder_model": active_route["model"],
            "builder_vendor": active_route["vendor"],
        })
        return 0
    finally:
        git(repo_dir, "worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(wt, ignore_errors=True)


def assert_clean_runner() -> None:
    if Path("/home/runner/.codex/auth.json").exists():
        raise SystemExit("clean-runner violation: .codex/auth.json present")
    if Path("/home/runner/.gemini/antigravity-cli/antigravity-oauth-token").exists():
        raise SystemExit("clean-runner violation: antigravity oauth token present")
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        raise SystemExit("clean-runner violation: CLAUDE_CODE_OAUTH_TOKEN set")


def cmd_verify_and_open_pr(args: argparse.Namespace) -> int:
    assert_clean_runner()
    ensure_make()
    repo_dir = Path(args.repo_dir).resolve()
    in_dir = Path(args.in_dir).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    gh_repo = os.environ["GH_REPO"]
    gh_token = os.environ["GH_TOKEN"]

    if args.build_status == "quota_queued":
        issue_num = int(args.issue_number)
        gh("label", "create", "factory:queued", "-R", gh_repo, "--color", "FBCA04", "--description", "Queued awaiting AI quota reset", "--force")
        gh("issue", "edit", str(issue_num), "-R", gh_repo, "--add-label", "factory:queued")
        gh("issue", "comment", str(issue_num), "-R", gh_repo, "--body", "All runner AI quotas are temporarily exhausted (`factory:queued`). The hourly schedule will resume automatically once any vendor resets.")
        write_outputs({"need_proof": "false"})
        return 0

    meta = json.loads((in_dir / "build-meta.json").read_text(encoding="utf-8"))
    base_sha, test_commit, cand_head = meta["base_sha"], meta["test_commit"], meta["cand_head"]
    issue_num, branch = int(meta["issue_number"]), str(meta["branch"])
    cfg, _ = load_factory_md(repo_dir)
    test_dir = str(cfg["test_dir"]).strip("/")
    red_cmd = str(cfg["red_cmd"])
    protected_paths = [str(p).rstrip("/") for p in (cfg.get("protected_paths") or []) if str(p).strip()]

    git(repo_dir, "fetch", str(in_dir / "candidate.bundle"), f"refs/heads/{branch}:refs/factory/candidate")
    if git(repo_dir, "rev-parse", "refs/factory/candidate").stdout.strip() != cand_head:
        raise SystemExit("bundle head mismatch")
    git(repo_dir, "merge-base", "--is-ancestor", base_sha, test_commit)
    git(repo_dir, "merge-base", "--is-ancestor", test_commit, cand_head)

    if protected_paths:
        diff_prot = git(repo_dir, "diff", "--name-only", base_sha, cand_head, "--", *protected_paths).stdout.strip()
        if diff_prot:
            raise SystemExit(f"protected paths modified: {diff_prot}")

    if test_commit != base_sha:
        diff_test_phase = git(repo_dir, "diff", "--name-only", base_sha, test_commit, "--", ".", f":(exclude){test_dir}/").stdout.strip()
        if diff_test_phase:
            raise SystemExit(f"test_commit changed files outside {test_dir}/: {diff_test_phase}")
        diff_frozen = git(repo_dir, "diff", "--name-only", test_commit, cand_head, "--", test_dir).stdout.strip()
        if diff_frozen:
            raise SystemExit(f"implementer modified frozen tests: {diff_frozen}")

    # Clean verify RED -> GREEN in fresh temp worktrees
    with tempfile.TemporaryDirectory() as tmp:
        if test_commit != base_sha:
            wt_red = Path(tmp) / "red"
            git(repo_dir, "worktree", "add", "--detach", str(wt_red), test_commit)
            try:
                run(["/bin/bash", "-euo", "pipefail", "-c", "make install"], cwd=wt_red)
                if subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", red_cmd], cwd=str(wt_red)).returncode == 0:
                    raise SystemExit("Clean verify RED check failed: tests already passed at test_commit")
            finally:
                git(repo_dir, "worktree", "remove", "--force", str(wt_red), check=False)

        wt_green = Path(tmp) / "green"
        git(repo_dir, "worktree", "add", "--detach", str(wt_green), cand_head)
        try:
            run(["/bin/bash", "-euo", "pipefail", "-c", "make install && make verify"], cwd=wt_green)
        finally:
            git(repo_dir, "worktree", "remove", "--force", str(wt_green), check=False)

    # Push branch & open/update PR
    basic = base64.b64encode(f"x-access-token:{gh_token}".encode("utf-8")).decode("ascii")
    git(
        repo_dir,
        "-c", "core.hooksPath=/dev/null",
        "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}",
        "push", "--force", f"https://github.com/{gh_repo}.git", f"{cand_head}:refs/heads/{branch}",
    )

    body = (
        f"Automated Mission for #{issue_num} ({meta.get('slice_specs') or 'mission'}) by `technoob-factory/.github`.\n\n"
        f"| Field | Value |\n| --- | --- |\n"
        f"| Builder | `{meta['builder_model']}` (`{meta['builder_vendor']}`) |\n"
        f"| Base SHA | `{base_sha}` |\n"
        f"| Test Commit | `{test_commit}` |\n"
        f"| Candidate SHA | `{cand_head}` |\n"
        f"| Clean Verify | `RED -> GREEN PASS` |\n\n"
        f"Closes #{issue_num}\n\n"
        f"<!-- factory-build-meta: {json.dumps(meta, separators=(',', ':'))} -->\n"
    )
    title = f"feat({meta.get('slice_specs') or 'mission'}): factory mission for #{issue_num}"
    existing = json.loads(gh("pr", "list", "-R", gh_repo, "--head", branch, "--state", "open", "--json", "number"))
    if existing:
        pr_num = int(existing[0]["number"])
        gh("pr", "edit", str(pr_num), "-R", gh_repo, "--title", title, "--body-file", "-", input_text=body)
    else:
        gh("pr", "create", "-R", gh_repo, "--base", "main", "--head", branch, "--title", title, "--body-file", "-", input_text=body)
        existing = json.loads(gh("pr", "list", "-R", gh_repo, "--head", branch, "--state", "open", "--json", "number"))
        pr_num = int(existing[0]["number"])
    pr_url = gh("pr", "view", str(pr_num), "-R", gh_repo, "--json", "url", "-q", ".url").strip()

    # Dispatch CI verify explicitly (GITHUB_TOKEN push does not auto-trigger pull_request)
    try:
        gh("workflow", "run", "ci.yml", "-R", gh_repo, "--ref", branch)
    except RuntimeError as exc:
        print(f"::warning::ci.yml dispatch warning: {exc}")

    # Build sanitized Blind Proof prompt (NO builder logs, NO OAuth creds)
    sections = [
        "You are the Blind Cross-Vendor Proof reviewer of an AI Software Factory. Inspect strictly whether the implementation satisfies the issue, specs, and frozen tests without hidden workarounds or mocks.",
        f"## Issue #{issue_num}: {meta.get('issue_title', '')}",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        wt_cand = Path(tmp) / "cand"
        git(repo_dir, "worktree", "add", "--detach", str(wt_cand), cand_head)
        try:
            for sid in re.findall(r"(?:SVC|SCR)-\d{3}", str(meta.get("slice_specs", ""))):
                for sp in sorted((wt_cand / "docs" / "specs").glob(f"*/{sid}-*.md")):
                    sections.append(f"## Spec {sid} ({sp.relative_to(wt_cand)})\n\n{sp.read_text(encoding='utf-8')}")
            if test_commit != base_sha:
                for rel in git(repo_dir, "diff", "--name-only", base_sha, test_commit, "--", test_dir).stdout.split():
                    sections.append(f"## Frozen test `{rel}`\n\n```\n{git(repo_dir, 'show', f'{test_commit}:{rel}').stdout}```")
            diff = git(repo_dir, "diff", "--unified=5", test_commit, cand_head, "--", ".", ":(exclude)uv.lock", ":(exclude)pnpm-lock.yaml", f":(exclude){test_dir}/").stdout
            sections.append(f"## Implementation diff\n\n```diff\n{diff}```")
        finally:
            git(repo_dir, "worktree", "remove", "--force", str(wt_cand), check=False)

    manifest = in_dir / "capture-evidence" / "capture-manifest.json"
    if manifest.is_file():
        sections.append(f"## Capture manifest\n\n```json\n{manifest.read_text(encoding='utf-8')}\n```")

    sections.append(
        "## Answer format\nReply with ONE JSON object and nothing else:\n"
        '{"verdict": "PASS|FAIL|PARTIAL", "summary": "<= 600 chars", '
        '"findings": [{"severity": "critical|major|minor|info", "file_line": "path:line", "message": "..."}]}'
    )
    prompt = "\n\n".join(sections)
    if len(prompt) > PROMPT_CHAR_LIMIT:
        prompt = prompt[:PROMPT_CHAR_LIMIT] + "\n\n[truncated: reply PARTIAL if insufficient]"

    meta["pr_number"] = pr_num
    meta["pr_url"] = pr_url
    (out_dir / "prompt.md").write_text(prompt, encoding="utf-8")
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    post_ingest(
        repo=gh_repo,
        issue_number=issue_num,
        issue_title=str(meta.get("issue_title", f"Issue #{issue_num}")),
        oracle=str(cfg.get("oracle", "atlas")),
        stage="proof",
        status="running",
        head_sha=cand_head,
        pr_url=pr_url,
        proof_verdict="PENDING",
        builder_model=str(meta["builder_model"]),
        builder_vendor=str(meta["builder_vendor"]),
        evidence_manifest=manifest if manifest.is_file() else None,
        evidence_url=f"https://github.com/{gh_repo}/actions/runs/{meta.get('build_run_id', '')}",
    )
    write_outputs({
        "need_proof": "true",
        "pr_number": pr_num,
        "pr_url": pr_url,
        "cand_head": cand_head,
        "builder_vendor": meta["builder_vendor"],
    })
    return 0


def cmd_blind_proof(args: argparse.Namespace) -> int:
    in_dir = Path(args.in_dir).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = json.loads((in_dir / "meta.json").read_text(encoding="utf-8"))
    builder_vendor = str(meta["builder_vendor"]).strip().lower()
    prompt_text = (in_dir / "prompt.md").read_text(encoding="utf-8")

    # Scrub builder vendor auth proactively
    if builder_vendor == "openai":
        os.environ.pop("OPENAI_API_KEY", None)
    elif builder_vendor == "anthropic":
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        os.environ.pop("ANTHROPIC_API_KEY", None)
    elif builder_vendor == "google":
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("GOOGLE_API_KEY", None)

    all_routes = discover_routes(allow_agy_for_write=True)
    cross_routes = [r for r in all_routes if r["vendor"].lower() != builder_vendor]
    if not cross_routes:
        (out_dir / "status.txt").write_text("quota_queued", encoding="utf-8")
        (out_dir / "answer.txt").write_text("", encoding="utf-8")
        (out_dir / "proof-engine.json").write_text("{}", encoding="utf-8")
        return 0

    work_dir = Path("/tmp/blind-proof")
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    exhausted: set[str] = set()
    route, answer = run_with_waterfall(cross_routes, exhausted, prompt_text, work_dir, None, out_dir, "blind-proof", readonly=True)
    if route is None:
        (out_dir / "status.txt").write_text("quota_queued", encoding="utf-8")
        (out_dir / "answer.txt").write_text("", encoding="utf-8")
        (out_dir / "proof-engine.json").write_text("{}", encoding="utf-8")
        return 0

    (out_dir / "status.txt").write_text("ok", encoding="utf-8")
    (out_dir / "answer.txt").write_text(answer, encoding="utf-8")
    (out_dir / "proof-engine.json").write_text(json.dumps({"proof_model": route["model"], "proof_vendor": route["vendor"]}), encoding="utf-8")
    return 0


def parse_verdict(text: str) -> dict[str, object]:
    decoder = json.JSONDecoder()
    data: dict[str, object] | None = None
    idx = 0
    while True:
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, pos)
            if isinstance(obj, dict) and "verdict" in obj:
                data = obj
                break
            idx = end
        except json.JSONDecodeError:
            idx = pos + 1
    if data is None:
        raise ValueError("no JSON verdict object found in proof output")
    verdict = str(data.get("verdict", "")).upper()
    if verdict not in VERDICTS:
        raise ValueError(f"invalid verdict {verdict!r}")
    findings = []
    for f in (data.get("findings") or [])[:200]:
        fl = str(f.get("file_line", "")).strip()[:300]
        findings.append({
            "severity": (str(f.get("severity", "info")).strip() or "info")[:20],
            "file_line": fl if FILE_LINE_RE.match(fl) else "-:0",
            "message": (str(f.get("message", "")).strip() or "-")[:2000],
        })
    return {"verdict": verdict, "summary": str(data.get("summary", "")).strip()[:600], "findings": findings}


def cmd_publish_and_merge(args: argparse.Namespace) -> int:
    assert_clean_runner()
    in_dir = Path(args.in_dir).resolve()
    raw_dir = Path(args.raw_dir).resolve()
    gh_repo = os.environ["GH_REPO"]
    meta = json.loads((in_dir / "meta.json").read_text(encoding="utf-8"))
    issue_num = int(meta["issue_number"])
    pr_num = int(meta["pr_number"])
    pr_url = str(meta["pr_url"])
    cand_head = str(meta["cand_head"])

    status_txt = (raw_dir / "status.txt").read_text(encoding="utf-8").strip()
    if status_txt == "quota_queued":
        gh("label", "create", "factory:queued", "-R", gh_repo, "--color", "FBCA04", "--description", "Queued awaiting AI quota reset", "--force")
        gh("issue", "edit", str(issue_num), "-R", gh_repo, "--add-label", "factory:queued")
        gh("pr", "comment", str(pr_num), "-R", gh_repo, "--body", "Cross-Vendor Blind Proof queued (`factory:queued`) until a non-builder AI quota resets.")
        return 0

    eng = json.loads((raw_dir / "proof-engine.json").read_text(encoding="utf-8"))
    proof_model, proof_vendor = str(eng["proof_model"]), str(eng["proof_vendor"]).lower()
    if proof_vendor == str(meta["builder_vendor"]).lower():
        raise SystemExit(f"same-vendor proof forbidden: {proof_vendor}")

    parsed = parse_verdict((raw_dir / "answer.txt").read_text(encoding="utf-8"))
    verdict = str(parsed["verdict"])
    icon = {"PASS": "✅", "FAIL": "❌", "PARTIAL": "⚠️"}[verdict]
    comment_lines = [
        "<!-- factory-proof-verdict -->",
        f"## Blind Proof Verdict: {verdict} {icon}",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Builder Model | `{meta['builder_model']}` (`{meta['builder_vendor']}`) |",
        f"| Proof Model | `{proof_model}` (`{proof_vendor}`) |",
        f"| Candidate SHA | `{cand_head}` |",
        "",
        f"**Summary**: {parsed['summary']}",
    ]
    if parsed["findings"]:
        comment_lines.extend(["", "### Findings", ""])
        for f in parsed["findings"]:
            comment_lines.append(f"- **[{f['severity']}]** `{f['file_line']}` — {f['message']}")
    pr_info = json.loads(gh("pr", "view", str(pr_num), "-R", gh_repo, "--json", "body,comments"))
    already_commented = any(
        "<!-- factory-proof-verdict -->" in (c.get("body") or "") and cand_head in (c.get("body") or "")
        for c in (pr_info.get("comments") or [])
    )
    if not already_commented:
        gh("pr", "comment", str(pr_num), "-R", gh_repo, "--body-file", "-", input_text="\n".join(comment_lines) + "\n")

    post_ingest(
        repo=gh_repo,
        issue_number=issue_num,
        issue_title=str(meta.get("issue_title", f"Issue #{issue_num}")),
        oracle=str(meta.get("oracle", "atlas")),
        stage="proof",
        status="ready" if verdict == "PASS" else "blocked",
        head_sha=cand_head,
        pr_url=pr_url,
        proof_verdict=verdict,
        builder_model=str(meta["builder_model"]),
        builder_vendor=str(meta["builder_vendor"]),
        proof_model=proof_model,
        proof_vendor=proof_vendor,
        findings=parsed["findings"],  # type: ignore[arg-type]
    )

    if verdict != "PASS":
        repairs = int(meta.get("proof_repairs") or 0)
        if repairs < 1:
            gh("workflow", "run", "factory.yml", "-R", gh_repo, "--ref", "main", "-f", f"issue_number={issue_num}")
            print(f"factory: proof verdict {verdict}; triggered automatic repair pass 1/1")
            return 0
        raise SystemExit(f"Blind Proof verdict {verdict} after repair budget exhausted")

    # Wait for CI `verify` check run on cand_head
    deadline = time.monotonic() + 600
    verify_state = "MISSING"
    while time.monotonic() < deadline:
        runs = json.loads(gh("api", f"repos/{gh_repo}/commits/{cand_head}/check-runs?check_name=verify&filter=latest")).get("check_runs", [])
        runs = [r for r in runs if r.get("head_sha") == cand_head]
        if runs and all(r.get("status") == "completed" for r in runs):
            concs = {str(r.get("conclusion")).upper() for r in runs}
            verify_state = "SUCCESS" if concs == {"SUCCESS"} else ",".join(sorted(concs))
            break
        time.sleep(15)
    if verify_state != "SUCCESS":
        raise SystemExit(f"refusing auto-merge: verify on {cand_head} is {verify_state}")

    pr_body = str(pr_info.get("body") or "")
    if not re.search(rf"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#{issue_num}\b", pr_body):
        raise SystemExit(f"refusing auto-merge: PR #{pr_num} body does not close #{issue_num}")
    issue_json = json.loads(gh("api", f"repos/{gh_repo}/issues/{issue_num}"))
    if "pull_request" in issue_json or not isinstance(issue_json.get("number"), int):
        raise SystemExit(f"refusing auto-merge: #{issue_num} is not a real GitHub Issue")

    # Squash merge pinned to cand_head
    for _ in range(4):
        try:
            gh("pr", "merge", str(pr_num), "-R", gh_repo, "--squash", "--delete-branch", "--match-head-commit", cand_head)
            break
        except RuntimeError as exc:
            if "not mergeable" in str(exc).lower() or "in progress" in str(exc).lower():
                time.sleep(5)
                continue
            raise
    merge_oid = gh("pr", "view", str(pr_num), "-R", gh_repo, "--json", "mergeCommit", "-q", ".mergeCommit.oid").strip()
    final_sha = merge_oid if SHA_RE.match(merge_oid) else cand_head

    # GitHub does not auto-close linked issues on PRs authored by app/github-actions.
    try:
        if str(issue_json.get("state", "")).lower() == "open":
            gh("issue", "close", str(issue_num), "-R", gh_repo, "--comment", f"Auto-merged via #{pr_num} (`{final_sha}`).")
    except RuntimeError:
        pass

    for lbl in ("factory:queued", "factory:run"):
        try:
            gh("issue", "edit", str(issue_num), "-R", gh_repo, "--remove-label", lbl)
        except RuntimeError:
            pass

    post_ingest(
        repo=gh_repo,
        issue_number=issue_num,
        issue_title=str(meta.get("issue_title", f"Issue #{issue_num}")),
        oracle=str(meta.get("oracle", "atlas")),
        stage="merge",
        status="merged",
        head_sha=final_sha,
        pr_url=pr_url,
        proof_verdict="PASS",
        builder_model=str(meta["builder_model"]),
        builder_vendor=str(meta["builder_vendor"]),
        proof_model=proof_model,
        proof_vendor=proof_vendor,
    )
    print(f"factory: auto-merged PR #{pr_num} (Issue #{issue_num}) at {final_sha}")
    return 0


def cmd_assert_agent_runner() -> int:
    for p in ("/var/run/secrets/kubernetes.io/serviceaccount/token", "/var/run/docker.sock", "/run/containerd/containerd.sock"):
        if os.path.exists(p):
            raise SystemExit(f"RB1 violation: {p} is mounted in agent runner")
    for cfg in ("/etc/claude-code/managed-settings.json", "/etc/codex/config.toml", "/etc/gemini-cli/settings.json"):
        if not os.path.isfile(cfg) or os.access(cfg, os.W_OK):
            raise SystemExit(f"RB1 violation: managed config {cfg} missing or writable")
    for bin_name in ("python3", "git", "gh", "bwrap"):
        if not shutil.which(bin_name):
            raise SystemExit(f"RB1 violation: required binary {bin_name} missing")
    bwrap_res = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--", "true"], capture_output=True, text=True)
    if bwrap_res.returncode != 0:
        raise SystemExit(f"RB1 violation: bwrap sandbox unavailable: {bwrap_res.stderr}")
    lan_res = subprocess.run(["curl", "--connect-timeout", "2", "-ks", "https://192.168.2.22:6443/version"], capture_output=True, text=True)
    if lan_res.returncode == 0:
        raise SystemExit("RB1 violation: RFC1918 K8s API reachable from agent runner")
    print("RB1 auth & egress isolation: OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("assert-agent-runner")

    p_build = sub.add_parser("build")
    p_build.add_argument("--repo-dir", required=True)
    p_build.add_argument("--mission-json", required=True)
    p_build.add_argument("--out-dir", required=True)

    p_verify = sub.add_parser("verify-and-open-pr")
    p_verify.add_argument("--repo-dir", required=True)
    p_verify.add_argument("--in-dir", required=True)
    p_verify.add_argument("--out-dir", required=True)
    p_verify.add_argument("--build-status", required=True)
    p_verify.add_argument("--issue-number", default="")

    p_proof = sub.add_parser("blind-proof")
    p_proof.add_argument("--in-dir", required=True)
    p_proof.add_argument("--out-dir", required=True)

    p_pub = sub.add_parser("publish-and-merge")
    p_pub.add_argument("--in-dir", required=True)
    p_pub.add_argument("--raw-dir", required=True)

    args = parser.parse_args()
    if args.cmd == "assert-agent-runner":
        return cmd_assert_agent_runner()
    if args.cmd == "build":
        return cmd_build(args)
    if args.cmd == "verify-and-open-pr":
        return cmd_verify_and_open_pr(args)
    if args.cmd == "blind-proof":
        return cmd_blind_proof(args)
    if args.cmd == "publish-and-merge":
        return cmd_publish_and_merge(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
