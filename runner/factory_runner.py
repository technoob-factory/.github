#!/usr/bin/env python3
"""Centralized zero-.sh Dark Factory runner for technoob-factory (Python 3.12 stdlib only).

Subcommands:
  assert-agent-runner  RB1 auth/egress isolation check on factory-k8s-agent-runner
  activate             Resolve event (issues, /plan, /build, /fix, sync-merge), sanitize, react 👀
  agent                Execute plan (read-only), build (Coordinator+Implementer+Capture), or fix
  verify-and-open-pr   Clean RED->GREEN verify, push branch, open/update Draft or [Draft] PR
  blind-proof          Zero-checkout review (Cross-Vendor Flagship -> Same-Vendor Flagship fallback)
  safe-outputs         Post plan/verdict, loop bounded repair (<= max_proof_repairs), promote Ready PR (NO auto-merge)
  redact               Scrub token/credential patterns in-place across an output directory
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
STRICT_ZERO_RC_QUOTA_RE = re.compile(
    r"(?i)(usage limit|weekly limit|hit your [^\n]{0,40}limit|quota exhausted|"
    r"try again at \d|resets\s+\d+\s*(?:am|pm|:)|sign-in can end|"
    r"authentication (?:failed|error|required)|not logged in|invalid api key)"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
FILE_LINE_RE = re.compile(r"^[^\s:][^:]*:\d+(?:[-:]\d+)?$")
SCENARIO_SPECS_RE = re.compile(r"(?:SVC|SCR)-\d{3}")
VERDICTS = {"PASS", "FAIL", "PARTIAL"}
PROMPT_CHAR_LIMIT = 450_000
ALLOWED_ACTORS = {"wasawaz", "wasawatp"}
EVIDENCE_KIND_MAP = {"screenshot": "screenshot", "http_trace": "http_trace", "apk": "apk"}

SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._-]{16,}"),
    re.compile(r"(?i)(x-access-token:)[^\s@]+"),
)
SECRET_ENV_VARS = (
    "MISSION_INGEST_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GH_TOKEN",
    "GITHUB_TOKEN",
)

EXECUTOR_ROUTES: list[dict[str, str]] = [
    {"id": "agy-hydrogen", "cli": "agy", "model": "gemini-4-hydrogen-high", "vendor": "google", "tier": "executor", "effort": "high"},
    {"id": "agy-sonnet", "cli": "agy", "model": "claude-sonnet-5-5-medium", "vendor": "anthropic", "tier": "executor", "effort": "medium"},
    {"id": "codex-med", "cli": "codex", "model": "gpt-6.1-sol", "vendor": "openai", "tier": "executor", "effort": "medium"},
    {"id": "claude-sonnet", "cli": "claude", "model": "claude-sonnet-5-5", "vendor": "anthropic", "tier": "executor", "effort": "medium"},
]
FLAGSHIP_ROUTES: list[dict[str, str]] = [
    {"id": "codex-high", "cli": "codex", "model": "gpt-6.1-sol", "vendor": "openai", "tier": "flagship", "effort": "high"},
    {"id": "claude-opus", "cli": "claude", "model": "claude-opus-5-5", "vendor": "anthropic", "tier": "flagship", "effort": "high"},
    {"id": "agy-opus", "cli": "agy", "model": "claude-opus-5-5-high", "vendor": "anthropic", "tier": "flagship", "effort": "high"},
    {"id": "agy-neon", "cli": "agy", "model": "gemini-4-neon-high", "vendor": "google", "tier": "flagship", "effort": "high"},
    {"id": "agy-carbon", "cli": "agy", "model": "gemini-4-carbon-high", "vendor": "google", "tier": "flagship", "effort": "high"},
]

DEFAULT_PLAN_INSTRUCTIONS = (
    "# Factory Plan\n"
    "Read the repository context and relevant specs in read-only mode. "
    "Produce a crisp Markdown implementation plan covering: (1) target files & architecture, "
    "(2) acceptance test coverage, (3) edge cases/risks, and (4) verification commands. Do not modify files."
)
DEFAULT_FIX_INSTRUCTIONS = (
    "# Factory PR Fix\n"
    "Address the reviewer feedback and /fix instructions cleanly on the existing PR branch "
    "without touching protected_paths or weakening frozen tests, then ensure `make verify` passes."
)

_AGY_REFRESH_CHECKED = False


def prepend_bin_dir() -> Path:
    bin_dir = Path("/tmp/factory-bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    if str(bin_dir) not in path_parts:
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}".rstrip(os.pathsep)
    return bin_dir


def ensure_make() -> None:
    """Provide a Python GNU-Make shim when `make` is absent in lab-arc-runner."""
    if shutil.which("make"):
        return
    bin_dir = prepend_bin_dir()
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


def agy_runtime_env() -> dict[str, str]:
    env = dict(os.environ)
    if Path("/home/runner").is_dir():
        env.setdefault("GEMINI_CLI_HOME", "/home/runner")
    env.setdefault("GOOGLE_GENAI_USE_GCA", "true")
    return env


def ensure_agy_fresh() -> None:
    """Refresh rootless agy CLI in /tmp/factory-bin on K8s ARC if Gemini 4 Hydrogen/Neon are missing."""
    global _AGY_REFRESH_CHECKED
    if _AGY_REFRESH_CHECKED or not Path("/home/runner").is_dir() or not shutil.which("agy"):
        return
    _AGY_REFRESH_CHECKED = True
    bin_dir = prepend_bin_dir()
    env = agy_runtime_env()
    try:
        res = subprocess.run(["agy", "models"], env=env, capture_output=True, text=True, timeout=20)
        text = res.stdout + "\n" + res.stderr
        if "gemini-4-hydrogen-high" in text and "gemini-4-neon-high" in text:
            return
    except Exception:
        pass
    print("factory: updating rootless agy CLI into /tmp/factory-bin for Gemini 4 Neon/Hydrogen...", flush=True)
    try:
        subprocess.run(
            ["/bin/bash", "-c", f"curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir {bin_dir}"],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    except Exception as exc:
        print(f"::warning::agy rootless refresh failed: {exc}")


def write_outputs(data: dict[str, object]) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if not out_file:
        return
    with open(out_file, "a", encoding="utf-8") as fh:
        for k, v in data.items():
            s = str(v).replace("\n", " ").strip()
            fh.write(f"{k}={s}\n")


def append_step_summary(markdown_text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown_text.rstrip() + "\n\n")


def sanitize_text(text: str) -> str:
    """Strip hidden HTML/script tags and neutralize @mentions outside inline code spans."""
    cleaned = re.sub(r"(?is)<script\b.*?</script>", "", text or "")
    cleaned = re.sub(r"(?s)<!--.*?-->", "", cleaned)
    parts = re.split(r"(`[^`\n]*`)", cleaned)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"(?<![A-Za-z0-9_/`])(@[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)", r"`\1`", parts[i])
    return "".join(parts)


def redact_secrets(text: str) -> str:
    """Scrub known credential patterns and live secret env values from text."""
    redacted = text
    for env_key in SECRET_ENV_VARS:
        val = os.environ.get(env_key, "")
        if val and len(val) >= 6:
            redacted = redacted.replace(val, f"[REDACTED:{env_key}]")
    for pat in SECRET_PATTERNS:
        if pat.groups >= 1:
            redacted = pat.sub(r"\1[REDACTED]", redacted)
        else:
            redacted = pat.sub("[REDACTED]", redacted)
    return redacted


def redact_directory(target_dir: Path) -> int:
    if not target_dir.is_dir():
        return 0
    touched = 0
    for path in target_dir.rglob("*"):
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        cleaned = redact_secrets(raw)
        if cleaned != raw:
            path.write_text(cleaned, encoding="utf-8")
            touched += 1
    return touched


def parse_scalar(val: str) -> object:
    val = val.strip()
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [str(parse_scalar(part)).strip() for part in inner.split(",") if part.strip()]
    return val


def normalize_auto_mode(raw: object) -> str:
    val = str(raw or "").strip().lower()
    if val in ("full", "auto", "plan-build-fix"):
        return "full"
    if val in ("plan-only", "plan"):
        return "plan-only"
    if val in ("build-only", "build"):
        return "build-only"
    if val in ("manual", "off", "none"):
        return "manual"
    return "full"


def load_workflow_md(repo_dir: Path, filename: str = "factory.md") -> tuple[dict[str, object], str]:
    defaults: dict[str, object] = {
        "oracle": "atlas",
        "role": "ops",
        "test_dir": "tests",
        "red_cmd": "make test",
        "capture_in_build": True,
        "auto_mode": "full",
        "draft": False,
        "max_proof_repairs": 2,
        "hide_older_comments": True,
        "toolchains": [],
        "protected_paths": [".github/", "AGENTS.md", "CONTEXT.md", "Makefile", "docs/specs/"],
    }
    md_path = repo_dir / ".github" / "workflows" / filename
    if not md_path.is_file():
        return defaults, ""
    text = md_path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return defaults, text
    m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n(.*))?$", text, re.S)
    if not m:
        return defaults, text
    fm_lines = m.group(1).splitlines()
    body = m.group(2) or ""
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


def load_factory_md(repo_dir: Path) -> tuple[dict[str, object], str]:
    return load_workflow_md(repo_dir, "factory.md")


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, check=check, capture_output=True, text=True)


def gh(*args: str, input_text: str | None = None) -> str:
    res = subprocess.run(["gh", *args], input=input_text, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed ({res.returncode}): {res.stderr.strip()}")
    return res.stdout


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True)


def add_reaction(repo: str, *, issue_number: int | None = None, comment_id: int | None = None, content: str = "eyes") -> None:
    try:
        if comment_id:
            gh("api", f"repos/{repo}/issues/comments/{comment_id}/reactions", "-f", f"content={content}")
        elif issue_number:
            gh("api", f"repos/{repo}/issues/{issue_number}/reactions", "-f", f"content={content}")
    except RuntimeError as exc:
        print(f"::notice::reaction ({content}) skipped: {exc}")


def minimize_older_comments(repo: str, issue_or_pr_number: int, marker: str, keep_body_substring: str = "") -> None:
    try:
        raw = gh("api", f"repos/{repo}/issues/{issue_or_pr_number}/comments?per_page=100")
        comments = json.loads(raw)
    except Exception as exc:
        print(f"::notice::minimize_older_comments list skipped: {exc}")
        return
    mutation = "mutation($id:ID!){minimizeComment(input:{subjectId:$id,classifier:OUTDATED}){minimizedComment{isMinimized}}}"
    for c in comments:
        body = str(c.get("body") or "")
        node_id = str(c.get("node_id") or "")
        if not node_id or marker not in body:
            continue
        if keep_body_substring and keep_body_substring in body:
            continue
        try:
            gh("api", "graphql", "-f", f"query={mutation}", "-f", f"id={node_id}")
        except RuntimeError:
            pass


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
                    "kind": EVIDENCE_KIND_MAP.get(str(item.get("kind", "")).lower(), "http_trace"),
                    "label": clip(str(item.get("label") or item.get("file") or item.get("kind") or "artifact"), 120),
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


def fetch_agy_model_ids(env: dict[str, str] | None = None) -> set[str]:
    if not shutil.which("agy"):
        return set()
    try:
        res = subprocess.run(["agy", "models"], env=env or agy_runtime_env(), capture_output=True, text=True, timeout=20)
        if res.returncode != 0:
            return set()
        ids: set[str] = set()
        for line in res.stdout.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("Fetching"):
                continue
            token = stripped.split()[0].strip()
            if re.fullmatch(r"[a-z0-9][a-z0-9.-]+", token):
                ids.add(token)
        return ids
    except Exception:
        return set()


def _has_codex_auth() -> bool:
    return Path("/home/runner/.codex/auth.json").is_file() or bool(os.environ.get("OPENAI_API_KEY"))


def _has_claude_auth() -> bool:
    return bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY"))


def _has_agy_auth() -> bool:
    return bool(
        shutil.which("agy")
        and (
            Path("/home/runner/.gemini/antigravity-cli/antigravity-oauth-token").is_file()
            or Path("/home/runner/.gemini/jetski-standalone-oauth-token").is_file()
            or os.environ.get("GEMINI_API_KEY")
        )
    )


def discover_routes(role: str = "implement", escalate: bool = False) -> list[dict[str, str]]:
    """Return active CLI routes ordered by role tier (Executor vs Flagship)."""
    ensure_agy_fresh()
    codex_ok = _has_codex_auth()
    claude_ok = _has_claude_auth()
    agy_ok = _has_agy_auth()
    agy_ids = fetch_agy_model_ids() if agy_ok else set()

    def available(route: dict[str, str]) -> bool:
        cli = route["cli"]
        if cli == "codex":
            return codex_ok
        if cli == "claude":
            return claude_ok
        if cli == "agy":
            if not agy_ok:
                return False
            return (route["model"] in agy_ids) if agy_ids else True
        return False

    executors = [dict(r) for r in EXECUTOR_ROUTES if available(r)]
    flagships = [dict(r) for r in FLAGSHIP_ROUTES if available(r)]

    if role == "review":
        return flagships
    if role in ("coordinator", "plan") or escalate:
        return flagships + executors
    return executors + flagships


def is_valid_same_vendor_review(builder_model: str, builder_effort: str, candidate: dict[str, str]) -> bool:
    """Same-vendor review is allowed ONLY when the reviewer is Flagship tier and higher-level than builder."""
    if candidate.get("tier") != "flagship":
        return False
    if candidate["model"] != builder_model:
        return True
    return candidate["cli"] == "codex" and builder_effort == "medium" and candidate.get("effort") == "high"


def select_proof_routes(
    flagships: list[dict[str, str]],
    builder_vendor: str,
    builder_model: str,
    builder_effort: str,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    bv = builder_vendor.strip().lower()
    cross = [r for r in flagships if r["vendor"].lower() != bv]
    same_fallback = [
        r for r in flagships if r["vendor"].lower() == bv and is_valid_same_vendor_review(builder_model, builder_effort, r)
    ]
    return cross, same_fallback


def invoke_route(
    route: dict[str, str],
    prompt_text: str,
    work_dir: Path,
    readonly: bool,
    log_file: Path,
    *,
    allow_repo_read: bool = False,
) -> tuple[int, str]:
    env = dict(os.environ)
    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        env.pop(k, None)
    cli = route["cli"]
    effort = route.get("effort", "high")

    if cli == "codex":
        for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            env.pop(k, None)
        mode_flag = "read-only" if readonly else "workspace-write"
        cmd = [
            "codex", "exec", "--skip-git-repo-check", "--disable", "apps", "--disable", "plugins",
            "-C", str(work_dir), "-s", mode_flag, "-m", route["model"], "-c", f'model_reasoning_effort="{effort}"', "-",
        ]
        res = subprocess.run(cmd, cwd=str(work_dir), env=env, input=prompt_text, capture_output=True, text=True)
        full_log = redact_secrets(res.stdout + "\n" + res.stderr)
        log_file.write_text(full_log, encoding="utf-8")
        out = redact_secrets(res.stdout) if (res.returncode == 0 and res.stdout.strip()) else full_log
        return res.returncode, out

    if cli == "claude":
        for k in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            env.pop(k, None)
        if readonly:
            tools_arg = "Read,Grep,Glob" if allow_repo_read else ""
        else:
            tools_arg = "Read,Edit,Write,Grep,Glob,Bash"
        cmd = [
            "claude", "-p", "--model", route["model"], "--dangerously-skip-permissions", "--tools", tools_arg,
        ]
        res = subprocess.run(cmd, cwd=str(work_dir), env=env, input=prompt_text, capture_output=True, text=True)
        full_log = redact_secrets(res.stdout + "\n" + res.stderr)
        log_file.write_text(full_log, encoding="utf-8")
        out = redact_secrets(res.stdout) if (res.returncode == 0 and res.stdout.strip()) else full_log
        return res.returncode, out

    # agy CLI
    for k in ("OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        env.pop(k, None)
    env.update({k: v for k, v in agy_runtime_env().items() if k in ("GEMINI_CLI_HOME", "GOOGLE_GENAI_USE_GCA")})
    prompt_file = work_dir / ".factory-prompt.md"
    use_inline = readonly and not allow_repo_read and len(prompt_text.encode("utf-8")) < 90_000
    if not use_inline:
        prompt_file.write_text(prompt_text, encoding="utf-8")
    try:
        if use_inline:
            instruction = prompt_text
        elif readonly and allow_repo_read:
            instruction = "Read .factory-prompt.md and inspect files inside the repository in read-only mode, then output the requested Markdown response."
        elif readonly:
            instruction = "Reply with ONLY the single requested JSON object and nothing else after reading .factory-prompt.md."
        else:
            instruction = "Read .factory-prompt.md in full and execute all instructions inside the current working directory. Do not leave .factory-prompt.md untracked or ask questions."
        cmd = ["agy"]
        if readonly:
            cmd.append("--sandbox")
        cmd.extend(["--dangerously-skip-permissions", "--disable-slash-commands", "--model", route["model"], f"--print={instruction}"])
        res = subprocess.run(cmd, cwd=str(work_dir), env=env, capture_output=True, text=True)
        out = redact_secrets(res.stdout + "\n" + res.stderr)
        log_file.write_text(out, encoding="utf-8")
        return res.returncode, out
    finally:
        prompt_file.unlink(missing_ok=True)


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


def is_quota_failure(rc: int, out: str) -> bool:
    stripped = out.strip()
    if rc != 0:
        return bool(QUOTA_RE.search(stripped))
    if len(stripped) >= 600:
        return False
    return bool(STRICT_ZERO_RC_QUOTA_RE.search(stripped))


def run_with_waterfall(
    routes: list[dict[str, str]],
    exhausted: set[str],
    prompt_text: str,
    wt: Path,
    checkpoint_ref: str | None,
    log_dir: Path,
    tag: str,
    readonly: bool = False,
    allow_repo_read: bool = False,
) -> tuple[dict[str, str] | None, str]:
    for route in routes:
        rid = route["id"]
        if rid in exhausted:
            continue
        log_file = log_dir / f"{tag}-{rid}.log"
        print(f"factory: invoking {rid} ({route['model']} [{route['tier']}]) for {tag}...", flush=True)
        rc, out = invoke_route(route, prompt_text, wt, readonly=readonly, log_file=log_file, allow_repo_read=allow_repo_read)
        quota_hit = is_quota_failure(rc, out)
        if rc == 0 and not quota_hit:
            return route, out
        if quota_hit:
            print(f"factory: {rid} hit quota/auth limit ({tag}); falling back to next route", flush=True)
            exhausted.add(rid)
            if checkpoint_ref:
                reset_wt(wt, checkpoint_ref)
            continue
        print(f"::warning::factory: {rid} exited {rc} on {tag}; trying fallback if available", flush=True)
        exhausted.add(rid)
        if checkpoint_ref:
            reset_wt(wt, checkpoint_ref)
    return None, "ALL_ROUTES_EXHAUSTED"


def extract_existing_plan(issue: dict[str, object]) -> str:
    """Return the latest sanitized Implementation Plan comment from an Issue, if any."""
    comments = issue.get("comments") or []
    if not isinstance(comments, list):
        return ""
    matched = [str(c.get("body") or "") for c in comments if isinstance(c, dict) and "<!-- factory-plan-comment -->" in str(c.get("body") or "")]
    if not matched:
        return ""
    lines = matched[-1].splitlines()
    while lines and (
        not lines[0].strip()
        or lines[0].strip() == "<!-- factory-plan-comment -->"
        or lines[0].strip().startswith("## 🧠 Implementation Plan")
        or lines[0].strip().startswith("_Planner:")
    ):
        lines.pop(0)
    return sanitize_text("\n".join(lines)).strip()


def resolve_issue_mode(
    *,
    event_name: str,
    event_action: str,
    added_label: str,
    issue_labels: set[str],
    repo_auto_mode: str,
    dispatch_mode: str,
    slash_cmd: str,
    has_existing_plan: bool,
    has_open_pr: bool,
) -> tuple[str, bool, str]:
    """Resolve (action_mode, auto_plan, noop_reason) for Issue triggers and overrides."""
    repo_mode = normalize_auto_mode(repo_auto_mode)

    if event_name == "issue_comment":
        if slash_cmd == "/plan":
            return "plan", False, ""
        if slash_cmd == "/build":
            return "build", False, ""
        if slash_cmd == "/auto":
            return "build", (not has_existing_plan and not has_open_pr), ""

    if event_name == "workflow_dispatch":
        dm = dispatch_mode.strip().lower()
        if dm and dm != "default":
            norm = normalize_auto_mode(dm)
            eff = "full" if norm == "manual" else norm
        elif has_open_pr:
            eff = "build-only"
        else:
            eff = "full" if repo_mode == "manual" else repo_mode
        if eff == "plan-only":
            return "plan", False, ""
        if eff == "build-only":
            return "build", False, ""
        return "build", (not has_existing_plan and not has_open_pr), ""

    if event_name == "schedule":
        if "no-agent" in issue_labels:
            return "noop", False, "closed or no-agent"
        return "build", (repo_mode == "full" and not has_existing_plan and not has_open_pr), ""

    if event_name == "issues":
        if event_action == "labeled":
            if added_label not in {"factory:auto", "factory:run", "factory:plan", "factory:build"}:
                return "noop", False, f"ignored label {added_label!r}"
            if added_label == "factory:plan":
                if has_existing_plan:
                    return "noop", False, "plan already posted on issue; comment /plan to regenerate"
                return "plan", False, ""
            if added_label == "factory:build":
                return "build", False, ""
            return "build", (not has_existing_plan and not has_open_pr), ""

        if "no-agent" in issue_labels:
            return "noop", False, "closed or no-agent"
        if "factory:plan" in issue_labels:
            eff = "plan-only"
        elif "factory:build" in issue_labels:
            eff = "build-only"
        elif "factory:auto" in issue_labels or "factory:run" in issue_labels:
            eff = "full"
        else:
            eff = repo_mode

        if eff == "manual":
            return "noop", False, "auto_mode is manual"
        if eff == "plan-only":
            if has_existing_plan:
                return "noop", False, "plan already posted on issue; comment /plan to regenerate"
            return "plan", False, ""
        if eff == "build-only":
            return "build", False, ""
        return "build", (not has_existing_plan and not has_open_pr), ""

    return "build", (repo_mode == "full" and not has_existing_plan and not has_open_pr), ""


def extract_prior_meta_and_feedback(pr: dict[str, object]) -> tuple[dict[str, object] | None, str]:
    verdicts = [str(c.get("body") or "") for c in (pr.get("comments") or []) if "<!-- factory-proof-verdict -->" in str(c.get("body") or "")]
    m = re.search(r"<!-- factory-build-meta: (\{.*?\}) -->", str(pr.get("body") or ""))
    prior_meta = json.loads(m.group(1)) if m else None
    if prior_meta is not None and pr.get("headRefOid"):
        prior_meta["cand_head"] = pr["headRefOid"]
    feedback = ""
    if verdicts:
        feedback = "\n".join(
            ln for ln in verdicts[-1].splitlines() if not ln.startswith("| Proof Model |") and not ln.startswith("| Builder Model |")
        )
    return prior_meta, feedback


def cmd_activate(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo_dir).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    gh_repo = os.environ["GH_REPO"]
    event_name = os.environ.get("GITHUB_EVENT_NAME", args.event_name or "").strip()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    event: dict[str, object] = {}
    if event_path and Path(event_path).is_file():
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))

    cfg, _ = load_factory_md(repo_dir)
    tc = [str(x).strip() for x in (cfg.get("toolchains") or []) if str(x).strip()]
    toolchains_str = "," + ",".join(tc) + "," if tc else ""
    max_proof_repairs = int(cfg.get("max_proof_repairs") if cfg.get("max_proof_repairs") is not None else 2)
    input_draft = str(args.draft or "").strip().lower()
    want_draft = True if input_draft == "true" else bool(cfg.get("draft", False))

    def emit_noop(reason: str, mode: str = "noop", issue_num: str = "", pr_num: str = "") -> int:
        mission = {"noop": True, "mode": mode, "reason": reason, "issue_number": issue_num, "pr_number": pr_num}
        (out_dir / "mission.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
        (out_dir / "prompt.txt").write_text(f"NOOP ({reason})\n", encoding="utf-8")
        write_outputs({
            "noop": "true",
            "mode": mode,
            "toolchains": toolchains_str,
            "issue_number": issue_num,
            "pr_number": pr_num,
            "pr_head_ref": "",
            "want_draft": str(want_draft).lower(),
        })
        print(f"activate: noop ({reason})")
        return 0

    # 1. pull_request closed -> sync-merge (when a factory/* branch PR was merged by human)
    if event_name == "pull_request":
        pr_ev = event.get("pull_request") or {}
        if not isinstance(pr_ev, dict):
            return emit_noop("missing pull_request payload")
        merged = bool(pr_ev.get("merged"))
        head_ref = str((pr_ev.get("head") or {}).get("ref", ""))
        pr_num = int(pr_ev.get("number") or 0)
        if str(event.get("action", "")) != "closed" or not merged or not head_ref.startswith("factory/"):
            return emit_noop("pull_request not a merged factory PR")
        mission = {
            "noop": False,
            "mode": "sync-merge",
            "repo": gh_repo,
            "pr_number": pr_num,
            "pr_head_ref": head_ref,
        }
        (out_dir / "mission.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
        (out_dir / "prompt.txt").write_text(f"sync-merge for PR #{pr_num}\n", encoding="utf-8")
        write_outputs({
            "noop": "false",
            "mode": "sync-merge",
            "toolchains": toolchains_str,
            "issue_number": "",
            "pr_number": pr_num,
            "pr_head_ref": head_ref,
            "want_draft": str(want_draft).lower(),
        })
        return 0

    mode = "build"
    slash_cmd = ""
    issue_num = (args.issue_number or "").strip()
    pr_num = ""
    pr_head_ref = ""
    comment_id: int | None = None
    comment_text = ""

    # 2. issue_comment slash commands (/plan, /build, /auto, /fix)
    if event_name == "issue_comment":
        comment = event.get("comment") or {}
        issue_ev = event.get("issue") or {}
        actor = str((comment.get("user") or {}).get("login") or event.get("sender", {}).get("login", ""))
        if actor not in ALLOWED_ACTORS:
            return emit_noop(f"comment actor {actor!r} not authorized")
        raw_body = str(comment.get("body") or "").strip()
        comment_id = int(comment.get("id") or 0) or None
        is_pr = "pull_request" in issue_ev
        item_num = int(issue_ev.get("number") or 0)
        if not item_num:
            return emit_noop("missing issue/PR number in comment event")
        if re.match(r"^/plan(?:\s|$)", raw_body, re.I) and not is_pr:
            slash_cmd = "/plan"
            mode = "plan"
            issue_num = str(item_num)
            comment_text = sanitize_text(raw_body[len("/plan"):].strip())
        elif re.match(r"^/build(?:\s|$)", raw_body, re.I) and not is_pr:
            slash_cmd = "/build"
            mode = "build"
            issue_num = str(item_num)
            comment_text = sanitize_text(raw_body[len("/build"):].strip())
        elif re.match(r"^/auto(?:\s|$)", raw_body, re.I) and not is_pr:
            slash_cmd = "/auto"
            mode = "build"
            issue_num = str(item_num)
            comment_text = sanitize_text(raw_body[len("/auto"):].strip())
        elif re.match(r"^/fix(?:\s|$)", raw_body, re.I) and is_pr:
            slash_cmd = "/fix"
            mode = "fix"
            pr_num = str(item_num)
            comment_text = sanitize_text(raw_body[len("/fix"):].strip())
        else:
            return emit_noop("comment is not an applicable /plan, /build, /auto, or /fix command")

    if mode == "fix":
        pr = json.loads(gh("pr", "view", pr_num, "-R", gh_repo, "--json", "number,title,body,state,headRefName,headRefOid,baseRefName,isDraft,labels,comments,reviews"))
        if str(pr.get("state", "")).upper() != "OPEN":
            return emit_noop(f"PR #{pr_num} is not OPEN", mode="fix", pr_num=pr_num)
        pr_head_ref = str(pr.get("headRefName") or "")
        if not pr_head_ref:
            return emit_noop(f"PR #{pr_num} missing headRefName", mode="fix", pr_num=pr_num)
        if comment_id:
            add_reaction(gh_repo, comment_id=comment_id, content="eyes")
        prior_meta, proof_feedback = extract_prior_meta_and_feedback(pr)
        linked_issue_num = 0
        if prior_meta and prior_meta.get("issue_number"):
            linked_issue_num = int(prior_meta["issue_number"])
        else:
            m_close = re.search(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b", str(pr.get("body") or ""))
            if m_close:
                linked_issue_num = int(m_close.group(1))
        issue_data: dict[str, object] = {"number": linked_issue_num, "title": str(pr.get("title") or ""), "body": ""}
        if linked_issue_num:
            try:
                issue_data = json.loads(gh("issue", "view", str(linked_issue_num), "-R", gh_repo, "--json", "number,title,body,state,labels"))
            except RuntimeError:
                pass
        issue_data["title"] = sanitize_text(str(issue_data.get("title") or pr.get("title") or ""))
        issue_data["body"] = sanitize_text(str(issue_data.get("body") or ""))
        review_snippets = [
            f"- @{r.get('author', {}).get('login', 'reviewer')}: {sanitize_text(str(r.get('body') or ''))}"
            for r in (pr.get("reviews") or [])[-5:]
            if str(r.get("body") or "").strip()
        ]
        fix_prompt_summary = comment_text or proof_feedback or "\n".join(review_snippets) or "Fix issues reported on the PR."
        mission = {
            "noop": False,
            "mode": "fix",
            "repo": gh_repo,
            "issue_number": linked_issue_num,
            "pr_number": int(pr_num),
            "pr_head_ref": pr_head_ref,
            "pr_base_ref": str(pr.get("baseRefName") or "main"),
            "pr_title": sanitize_text(str(pr.get("title") or "")),
            "pr_url": str(pr.get("url") or f"https://github.com/{gh_repo}/pull/{pr_num}"),
            "comment_id": comment_id,
            "comment_text": comment_text,
            "review_feedback": "\n".join(review_snippets),
            "issue": issue_data,
            "prior_meta": prior_meta,
            "proof_feedback": sanitize_text(proof_feedback),
            "max_proof_repairs": max_proof_repairs,
            "want_draft": want_draft,
        }
        (out_dir / "mission.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
        (out_dir / "prompt.txt").write_text(fix_prompt_summary + "\n", encoding="utf-8")
        write_outputs({
            "noop": "false",
            "mode": "fix",
            "toolchains": toolchains_str,
            "issue_number": str(linked_issue_num or ""),
            "pr_number": pr_num,
            "pr_head_ref": pr_head_ref,
            "want_draft": str(want_draft).lower(),
        })
        return 0

    # Resolve Issue for plan / build (switchable via repo auto_mode, labels, /plan, /build, /auto, dispatch mode)
    if not issue_num:
        queued = json.loads(gh("issue", "list", "-R", gh_repo, "--label", "factory:queued", "--state", "open", "--limit", "5", "--json", "number"))
        if not queued:
            return emit_noop("no queued issues", mode=mode)
        issue_num = str(sorted(queued, key=lambda x: int(x["number"]))[0]["number"])

    issue = json.loads(gh("issue", "view", issue_num, "-R", gh_repo, "--json", "number,title,body,state,labels,comments"))
    if str(issue.get("state", "")).upper() != "OPEN":
        return emit_noop("issue is not OPEN", mode=mode, issue_num=issue_num)

    labels = {str(lbl["name"]) for lbl in (issue.get("labels") or [])}
    existing_plan = extract_existing_plan(issue)
    issue.pop("comments", None)
    issue["title"] = sanitize_text(str(issue.get("title") or ""))
    issue["body"] = sanitize_text(str(issue.get("body") or ""))

    prs = (
        json.loads(gh("pr", "list", "-R", gh_repo, "--head", f"factory/issue-{issue_num}", "--state", "open", "--json", "number,headRefOid,body,comments"))
        if slash_cmd != "/plan"
        else []
    )
    event_action = str(event.get("action") or "").strip()
    added_label = str((event.get("label") or {}).get("name", "")).strip() if event_name == "issues" else ""
    dispatch_mode = str(getattr(args, "mode", "") or "").strip()
    repo_auto_mode = normalize_auto_mode(cfg.get("auto_mode", "full"))

    mode, auto_plan, noop_reason = resolve_issue_mode(
        event_name=event_name,
        event_action=event_action,
        added_label=added_label,
        issue_labels=labels,
        repo_auto_mode=repo_auto_mode,
        dispatch_mode=dispatch_mode,
        slash_cmd=slash_cmd,
        has_existing_plan=bool(existing_plan),
        has_open_pr=bool(prs),
    )
    if mode == "noop":
        return emit_noop(noop_reason or "skipped by auto_mode policy", mode="noop", issue_num=issue_num)

    if mode == "plan":
        if comment_id:
            add_reaction(gh_repo, comment_id=comment_id, content="eyes")
        else:
            add_reaction(gh_repo, issue_number=int(issue_num), content="eyes")
        mission = {
            "noop": False,
            "mode": "plan",
            "repo": gh_repo,
            "issue_number": int(issue_num),
            "comment_id": comment_id,
            "comment_text": comment_text,
            "issue": issue,
        }
        (out_dir / "mission.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
        (out_dir / "prompt.txt").write_text(f"# Issue #{issue_num}: {issue['title']}\n\n{issue['body']}\n\n{comment_text}\n", encoding="utf-8")
        write_outputs({
            "noop": "false",
            "mode": "plan",
            "toolchains": toolchains_str,
            "issue_number": issue_num,
            "pr_number": "",
            "pr_head_ref": "",
            "want_draft": "false",
        })
        return 0

    # mode == "build"
    prior_meta, proof_feedback = None, ""
    if prs:
        pr = prs[0]
        verdicts = [c.get("body") or "" for c in (pr.get("comments") or []) if "<!-- factory-proof-verdict -->" in (c.get("body") or "")]
        if not verdicts:
            if event_name not in ("workflow_dispatch", "issue_comment"):
                return emit_noop("open PR awaiting proof", mode="build", issue_num=issue_num, pr_num=str(pr["number"]))
        else:
            latest = verdicts[-1]
            if "## Blind Proof Verdict: PASS" in latest and event_name != "workflow_dispatch":
                return emit_noop("PR already PASS (awaiting human merge)", mode="build", issue_num=issue_num, pr_num=str(pr["number"]))
            prior_meta, proof_feedback = extract_prior_meta_and_feedback(pr)

    if comment_id:
        add_reaction(gh_repo, comment_id=comment_id, content="eyes")
    else:
        add_reaction(gh_repo, issue_number=int(issue_num), content="eyes")

    mission = {
        "noop": False,
        "mode": "build",
        "repo": gh_repo,
        "issue_number": int(issue_num),
        "comment_id": comment_id,
        "comment_text": comment_text,
        "issue": issue,
        "auto_plan": auto_plan,
        "existing_plan": existing_plan,
        "prior_meta": prior_meta,
        "proof_feedback": sanitize_text(proof_feedback),
        "max_proof_repairs": max_proof_repairs,
        "want_draft": want_draft,
    }
    (out_dir / "mission.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
    (out_dir / "prompt.txt").write_text(f"# Issue #{issue_num}: {issue['title']}\n\n{issue['body']}\n", encoding="utf-8")
    write_outputs({
        "noop": "false",
        "mode": "build",
        "toolchains": toolchains_str,
        "issue_number": issue_num,
        "pr_number": "",
        "pr_head_ref": "",
        "want_draft": str(want_draft).lower(),
    })
    return 0


def _load_specs(repo_dir: Path, text: str) -> tuple[list[str], list[tuple[str, Path]]]:
    spec_ids = sorted(set(SCENARIO_SPECS_RE.findall(text)))
    specs: list[tuple[str, Path]] = []
    for sid in spec_ids:
        matches = sorted((repo_dir / "docs" / "specs").glob(f"*/{sid}-*.md"))
        if matches:
            specs.append((sid, matches[0]))
    return spec_ids, specs


def _execute_readonly_plan(
    work_dir: Path,
    repo_dir: Path,
    logs_dir: Path,
    issue_num: int,
    issue_title: str,
    issue_body: str,
    extra_note: str,
    specs: list[tuple[str, Path]],
    exhausted: set[str],
) -> tuple[dict[str, str] | None, str, str, dict[str, object]]:
    plan_cfg, plan_body = load_workflow_md(repo_dir, "plan.md")
    _, factory_body = load_factory_md(repo_dir)
    instructions = plan_body.strip() or DEFAULT_PLAN_INSTRUCTIONS

    parts = [
        instructions,
        "",
        "## Repo Build Instructions (Reference)",
        factory_body.strip(),
        "",
        f"## Issue #{issue_num}: {issue_title}",
        issue_body,
    ]
    if extra_note:
        parts.extend(["", "## Extra Instruction", extra_note])
    for sid, sp in specs:
        parts.extend(["", f"## Spec {sid} ({sp.relative_to(repo_dir)})", sp.read_text(encoding="utf-8")])
    parts.extend([
        "",
        "## Output Instructions",
        "Inspect the codebase read-only and output clean Markdown covering: "
        "1. Architecture & Target Files, 2. Acceptance Scenarios & Tests, 3. Edge Cases & Risks, 4. Verification Plan. "
        "Do NOT attempt to edit files or output shell secret dumps.",
    ])
    prompt = "\n".join(parts)

    routes = discover_routes("plan")
    if not routes:
        return None, "", prompt, plan_cfg
    route, answer = run_with_waterfall(
        routes, exhausted, prompt, work_dir, None, logs_dir, "plan", readonly=True, allow_repo_read=True
    )
    if route is None:
        return None, "", prompt, plan_cfg
    return route, redact_secrets(answer).strip(), prompt, plan_cfg


GH_COMMENT_MAX_CHARS = 60_000


def _truncate_github_comment(text: str, max_chars: int = GH_COMMENT_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    suffix = (
        f"\n\n...\n\n> _[Truncated from {len(text):,} characters to fit GitHub's "
        f"65,536-character comment limit. Full output is preserved in workflow artifacts / PR diff.]_\n"
    )
    keep = max(0, max_chars - len(suffix))
    return text[:keep].rstrip() + suffix


def _post_plan_comment(
    gh_repo: str,
    issue_num: int,
    plan_md: str,
    model: str,
    vendor: str,
    mode_label: str,
    hide_older: bool = True,
) -> None:
    if hide_older:
        minimize_older_comments(gh_repo, issue_num, "<!-- factory-plan-comment -->")
    comment_body = (
        "<!-- factory-plan-comment -->\n"
        "## 🧠 Implementation Plan\n\n"
        f"_Planner: `{model}` (`{vendor}`) — {mode_label}_\n\n"
        f"{redact_secrets(plan_md).strip()}\n"
    )
    gh("issue", "comment", str(issue_num), "-R", gh_repo, "--body-file", "-", input_text=_truncate_github_comment(comment_body))


def _run_plan_agent(repo_dir: Path, out_dir: Path, aw_dir: Path, logs_dir: Path, mission: dict[str, object]) -> int:
    issue = mission["issue"]
    assert isinstance(issue, dict)
    issue_num = int(issue["number"])
    issue_title = str(issue["title"])
    issue_body = str(issue.get("body") or "")
    extra_note = str(mission.get("comment_text") or "").strip()

    spec_ids, specs = _load_specs(repo_dir, f"{issue_title}\n{issue_body}\n{extra_note}")
    exhausted: set[str] = set()
    route, plan_md, prompt, plan_cfg = _execute_readonly_plan(
        repo_dir, repo_dir, logs_dir, issue_num, issue_title, issue_body, extra_note, specs, exhausted
    )
    (aw_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    if route is None:
        write_outputs({"status": "quota_queued", "issue_number": issue_num})
        return 0

    agent_output = {
        "mode": "plan",
        "model": route["model"],
        "vendor": route["vendor"],
        "items": [{"type": "add_comment", "target": issue_num, "body": plan_md}],
    }
    (out_dir / "plan-meta.json").write_text(json.dumps({
        "repo": mission.get("repo", ""),
        "issue_number": issue_num,
        "issue_title": issue_title,
        "comment_id": mission.get("comment_id"),
        "model": route["model"],
        "vendor": route["vendor"],
        "slice_specs": ",".join(spec_ids),
        "hide_older_comments": bool(plan_cfg.get("hide_older_comments", True)),
        "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
    }, indent=2), encoding="utf-8")
    (out_dir / "plan.md").write_text(plan_md + "\n", encoding="utf-8")
    (aw_dir / "agent_output.json").write_text(json.dumps(agent_output, indent=2), encoding="utf-8")
    write_outputs({
        "status": "planned",
        "issue_number": issue_num,
        "builder_model": route["model"],
        "builder_vendor": route["vendor"],
    })
    return 0


def cmd_agent(args: argparse.Namespace) -> int:
    ensure_make()
    repo_dir = Path(args.repo_dir).resolve()
    out_dir = Path(args.out_dir).resolve()
    aw_dir = out_dir / "aw"
    logs_dir = out_dir / "logs"
    capture_dir = out_dir / "capture-evidence"
    aw_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    capture_dir.mkdir(parents=True, exist_ok=True)

    mission = json.loads(Path(args.mission_json).read_text(encoding="utf-8"))
    if mission.get("noop"):
        print(f"agent: noop ({mission.get('reason', 'nothing to run')})")
        write_outputs({"status": "noop", "issue_number": mission.get("issue_number", "")})
        return 0

    mode = str(mission.get("mode", "build"))
    if mode == "plan":
        rc = _run_plan_agent(repo_dir, out_dir, aw_dir, logs_dir, mission)
        redact_directory(out_dir)
        return rc

    if mode == "sync-merge":
        write_outputs({"status": "noop"})
        return 0

    issue = mission.get("issue") or {}
    issue_num = int(mission.get("issue_number") or issue.get("number") or 0)
    issue_title = str(issue.get("title") or mission.get("pr_title") or f"Mission #{issue_num or mission.get('pr_number', 0)}")
    issue_body = str(issue.get("body") or "")
    cfg, md_body = load_factory_md(repo_dir)
    _, fix_body = load_workflow_md(repo_dir, "fix.md")
    test_dir = str(cfg["test_dir"]).strip("/")
    red_cmd = str(cfg["red_cmd"])
    oracle = str(cfg["oracle"])
    protected_paths = [str(p) for p in (cfg.get("protected_paths") or [])]

    head_sha = git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    if mode == "fix":
        base_ref = str(mission.get("pr_base_ref") or "main")
        mb = git(repo_dir, "merge-base", "HEAD", f"origin/{base_ref}", check=False)
        base_sha = mb.stdout.strip() if mb.returncode == 0 and SHA_RE.match(mb.stdout.strip()) else head_sha
    else:
        base_sha = head_sha

    spec_ids, specs = _load_specs(repo_dir, f"{issue_title}\n{issue_body}")

    wt = Path("/tmp/wt")
    git(repo_dir, "worktree", "remove", "--force", str(wt), check=False)
    shutil.rmtree(wt, ignore_errors=True)
    git(repo_dir, "worktree", "add", "--detach", str(wt), head_sha)
    try:
        git(wt, "config", "user.name", "technoob-factory[bot]")
        git(wt, "config", "user.email", "factory-bot@users.noreply.github.com")
        git(wt, "config", "core.hooksPath", "/dev/null")

        coord_routes = discover_routes("coordinator")
        impl_routes = discover_routes("implement", escalate=False)
        escalated_routes = discover_routes("implement", escalate=True)
        if not impl_routes:
            print("::warning::No builder AI credentials configured on runner; queuing.")
            write_outputs({"status": "quota_queued", "issue_number": issue_num})
            return 0
        exhausted: set[str] = set()

        prior_meta = mission.get("prior_meta") if isinstance(mission.get("prior_meta"), dict) else None
        proof_feedback = str(mission.get("proof_feedback") or "")
        proof_repairs = 0
        active_route: dict[str, str] | None = None

        (out_dir / "auto-plan.md").write_text("", encoding="utf-8")
        approved_plan = str(mission.get("existing_plan") or "").strip()
        auto_plan_model, auto_plan_vendor, plan_hide_older = "", "", True
        if mode == "build" and bool(mission.get("auto_plan")) and not prior_meta and not approved_plan:
            plan_route, plan_md, plan_prompt, plan_cfg = _execute_readonly_plan(
                wt,
                repo_dir,
                logs_dir,
                issue_num,
                issue_title,
                issue_body,
                str(mission.get("comment_text") or "").strip(),
                specs,
                exhausted,
            )
            reset_wt(wt, base_sha)
            (aw_dir / "plan_prompt.txt").write_text(plan_prompt, encoding="utf-8")
            if plan_route is None:
                write_outputs({"status": "quota_queued", "issue_number": issue_num})
                return 0
            approved_plan = plan_md
            auto_plan_model = plan_route["model"]
            auto_plan_vendor = plan_route["vendor"]
            plan_hide_older = bool(plan_cfg.get("hide_older_comments", True))
            (out_dir / "auto-plan.md").write_text(approved_plan + "\n", encoding="utf-8")

        def context_block() -> str:
            parts = [
                f"## Mission\nRepository: {mission.get('repo', 'local')}. Worktree: {wt}. Issue #{issue_num}.\n",
                f"### Issue #{issue_num}: {issue_title}\n\n{issue_body}\n",
            ]
            if approved_plan:
                parts.append(f"### Approved Implementation Plan\n\n{approved_plan}\n")
            for sid, sp in specs:
                parts.append(f"### Spec {sid} ({sp.relative_to(repo_dir)})\n\n{sp.read_text(encoding='utf-8')}\n")
            parts.append("### Protected paths (never modify)\n" + "\n".join(f"- `{p}`" for p in protected_paths))
            return "\n".join(parts)

        if mode == "fix":
            test_commit = str(prior_meta.get("test_commit") or base_sha) if prior_meta else base_sha
            if prior_meta and prior_meta.get("base_sha"):
                base_sha = str(prior_meta["base_sha"])
            guarded = protected_paths + ([f"{test_dir}/"] if test_commit != base_sha else [])
        elif prior_meta:
            prior_test = str(prior_meta["test_commit"])
            prior_cand = str(prior_meta["cand_head"])
            proof_repairs = int(prior_meta.get("proof_repairs") or 0) + 1
            max_rep = int(mission.get("max_proof_repairs") if mission.get("max_proof_repairs") is not None else cfg.get("max_proof_repairs", 2))
            if proof_repairs > max_rep:
                raise SystemExit(f"::error::proof_fix_budget ({max_rep}) exhausted")
            git(wt, "checkout", "-q", prior_test, "--", test_dir)
            git(wt, "add", "-A")
            if git(wt, "diff", "--cached", "--quiet", check=False).returncode != 0:
                git(wt, "commit", "-q", "-m", f"test({','.join(spec_ids) or 'mission'}): freeze acceptance tests for #{issue_num}")
            test_commit = git(wt, "rev-parse", "HEAD").stdout.strip()
            patch = git(wt, "diff", "--binary", prior_test, prior_cand, "--", ".", f":(exclude){test_dir}/").stdout
            if patch.strip():
                subprocess.run(["git", "-C", str(wt), "apply"], input=patch, check=True, text=True)
            restore_guarded(wt, test_commit, protected_paths + [f"{test_dir}/"])
            guarded = protected_paths + ([f"{test_dir}/"] if test_commit != base_sha else [])
        elif specs:
            coord_feedback = ""
            for c_attempt in range(2):
                extra = f"\n\nFix this validation error from your previous attempt (and write ONLY under `{test_dir}/`):\n{coord_feedback}" if coord_feedback else ""
                coord_prompt = (
                    f"{md_body}\n\n# Your role: COORDINATOR\n"
                    f"Write acceptance tests ONLY under `{test_dir}/` covering every `Scenario:` under `## Acceptance tests`.\n"
                    f"Include the exact `<SPEC-ID>: <Scenario title>` string in each test docstring or comment.\n"
                    f"Do NOT implement the feature or touch anything outside `{test_dir}/`.{extra}\n\n{context_block()}"
                )
                route, _ = run_with_waterfall(coord_routes, exhausted, coord_prompt, wt, base_sha, logs_dir, f"coordinator-{c_attempt + 1}")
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
            git(wt, "commit", "-q", "-m", f"test({','.join(spec_ids) or 'mission'}): freeze acceptance tests for #{issue_num}")
            test_commit = git(wt, "rev-parse", "HEAD").stdout.strip()
            run(["/bin/bash", "-euo", "pipefail", "-c", "make install"], cwd=wt)
            if subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", red_cmd], cwd=str(wt)).returncode == 0:
                raise SystemExit(f"RED preflight failed: `{red_cmd}` already passed at {test_commit}")
            guarded = protected_paths + [f"{test_dir}/"]
        else:
            test_commit = base_sha
            guarded = protected_paths

        # Implementer / Fixer phase with up to 3 repair loops + Executor -> Flagship escalation
        verify_feedback = ""
        attempt = 0
        last_impl_prompt = ""
        while True:
            impl_prompt_parts = [
                (fix_body.strip() or DEFAULT_FIX_INSTRUCTIONS) if mode == "fix" else md_body,
                f"\n# Your role: {'FIXER' if mode == 'fix' else 'IMPLEMENTER'} (attempt {attempt + 1})",
                "Implement the requested changes cleanly and ensure `make verify` passes without modifying guarded paths.",
            ]
            if f"{test_dir}/" not in guarded:
                impl_prompt_parts.append(
                    f"\nNOTE: No pre-frozen Coordinator spec ran for this issue (`{test_dir}/` is NOT guarded). "
                    f"You MUST add or update unit/regression tests inside `{test_dir}/` so `make verify` proves the change."
                )
            if mode == "fix":
                if mission.get("comment_text"):
                    impl_prompt_parts.append(f"\n## `/fix` Instruction from Human\n\n{mission['comment_text']}")
                if mission.get("review_feedback"):
                    impl_prompt_parts.append(f"\n## Recent PR Review Comments\n\n{mission['review_feedback']}")
            if proof_feedback and (proof_repairs > 0 or mode == "fix"):
                impl_prompt_parts.append(f"\n## Blind Proof Findings to Fix\n\n{proof_feedback}")
            if verify_feedback:
                impl_prompt_parts.append(f"\n## Previous `make verify` failure (tail)\n```\n{verify_feedback[-18000:]}\n```")
            impl_prompt_parts.append("\n" + context_block())
            last_impl_prompt = "\n".join(impl_prompt_parts)

            base_pool = escalated_routes if (attempt > 0 or proof_repairs > 0) else impl_routes
            if active_route and attempt == 0 and proof_repairs == 0 and mode == "build":
                ordered_routes = [r for r in base_pool if r["id"] != active_route["id"]]
                if active_route in base_pool:
                    ordered_routes = [active_route] + ordered_routes
            else:
                ordered_routes = base_pool

            route, _ = run_with_waterfall(ordered_routes, exhausted, last_impl_prompt, wt, None, logs_dir, f"implementer-{attempt + 1}")
            if route is None:
                write_outputs({"status": "quota_queued", "issue_number": issue_num})
                return 0
            active_route = route
            restore_guarded(wt, head_sha if mode == "fix" else test_commit, guarded)
            subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", "make install && make contract"], cwd=str(wt), check=False, capture_output=True, text=True)
            restore_guarded(wt, head_sha if mode == "fix" else test_commit, protected_paths)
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
        commit_verb = "fix" if mode == "fix" else "feat"
        target_label = f"PR #{mission.get('pr_number')}" if mode == "fix" else f"#{issue_num}"
        git(wt, "commit", "-q", "-m", f"{commit_verb}({','.join(spec_ids) or 'mission'}): update {target_label} ({active_route['model']})")
        cand_head = git(wt, "rev-parse", "HEAD").stdout.strip()

        capture_status = "delegated"
        if cfg.get("capture_in_build") and (wt / "scripts" / "capture.sh").is_file():
            env = dict(os.environ, CAPTURE_OUT=str(capture_dir))
            run(["/bin/bash", "scripts/capture.sh"], cwd=wt, env=env)
            capture_status = "captured"
        if git(wt, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise SystemExit("capture modified tracked files")

        branch = str(mission.get("pr_head_ref") or f"factory/issue-{issue_num}")
        git(wt, "update-ref", f"refs/heads/{branch}", cand_head)
        git(wt, "bundle", "create", str(out_dir / "candidate.bundle"), f"refs/heads/{branch}", f"^{base_sha}")

        aw_patch = git(wt, "diff", "--binary", base_sha, cand_head).stdout
        (aw_dir / "prompt.txt").write_text(last_impl_prompt, encoding="utf-8")
        (aw_dir / "aw.patch").write_text(aw_patch, encoding="utf-8")
        (aw_dir / "agent_output.json").write_text(json.dumps({
            "mode": mode,
            "items": [{
                "type": "create_pull_request",
                "branch": branch,
                "draft": bool(mission.get("want_draft", cfg.get("draft", False))),
                "patch_bytes": len(aw_patch.encode("utf-8")),
            }],
        }, indent=2), encoding="utf-8")

        meta = {
            "repo": mission.get("repo", ""),
            "mode": mode,
            "issue_number": issue_num,
            "issue_title": issue_title,
            "issue_body": issue_body[:20_000],
            "pr_number": mission.get("pr_number"),
            "comment_id": mission.get("comment_id"),
            "oracle": oracle,
            "slice_specs": ",".join(spec_ids),
            "branch": branch,
            "auto_plan_model": auto_plan_model,
            "auto_plan_vendor": auto_plan_vendor,
            "plan_hide_older_comments": plan_hide_older,
            "builder_engine": active_route["id"],
            "builder_model": active_route["model"],
            "builder_vendor": active_route["vendor"],
            "builder_tier": active_route["tier"],
            "builder_effort": active_route["effort"],
            "base_sha": base_sha,
            "test_commit": test_commit,
            "cand_head": cand_head,
            "verify_repairs": attempt,
            "proof_repairs": proof_repairs,
            "max_proof_repairs": int(mission.get("max_proof_repairs") if mission.get("max_proof_repairs") is not None else cfg.get("max_proof_repairs", 2)),
            "want_draft": bool(mission.get("want_draft", cfg.get("draft", False))),
            "hide_older_comments": bool(cfg.get("hide_older_comments", True)),
            "capture": capture_status,
            "build_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        }
        (out_dir / "build-meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        write_outputs({
            "status": "built",
            "issue_number": issue_num,
            "pr_number": mission.get("pr_number") or "",
            "cand_head": cand_head,
            "builder_model": active_route["model"],
            "builder_vendor": active_route["vendor"],
        })
        return 0
    finally:
        git(repo_dir, "worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(wt, ignore_errors=True)
        redact_directory(out_dir)


def assert_clean_runner() -> None:
    if Path("/home/runner/.codex/auth.json").exists():
        raise SystemExit("clean-runner violation: .codex/auth.json present")
    if Path("/home/runner/.gemini/antigravity-cli/antigravity-oauth-token").exists():
        raise SystemExit("clean-runner violation: antigravity oauth token present")
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        raise SystemExit("clean-runner violation: CLAUDE_CODE_OAUTH_TOKEN set")


def _strip_draft_prefix(title: str) -> str:
    return re.sub(r"^\[(?:Draft|WIP)\]\s*", "", title).strip()


def _ensure_draft_label(gh_repo: str) -> None:
    try:
        gh("label", "create", "draft", "-R", gh_repo, "--color", "FBCA04", "--description", "Draft PR awaiting verification", "--force")
    except RuntimeError:
        pass


def ensure_pr_wip(
    gh_repo: str,
    existing_pr: dict[str, object] | None,
    branch: str,
    clean_title: str,
    body: str,
    *,
    want_draft: bool = False,
) -> tuple[int, str, bool]:
    """Open or update PR in WIP/Draft state safely without hitting GITHUB_TOKEN GraphQL limits on ready promotion."""
    base_title = _strip_draft_prefix(clean_title)
    wip_title = f"[Draft] {base_title}" if want_draft else f"[WIP] {base_title}"
    if existing_pr:
        pr_num = int(existing_pr["number"])
        is_draft = bool(existing_pr.get("isDraft"))
        native_draft = is_draft
        if want_draft and not is_draft:
            try:
                gh("pr", "ready", str(pr_num), "-R", gh_repo, "--undo")
                native_draft = True
            except RuntimeError:
                native_draft = False
        target_title = base_title if (want_draft and native_draft) else wip_title
        gh("pr", "edit", str(pr_num), "-R", gh_repo, "--title", target_title, "--body-file", "-", input_text=body)
        if not (want_draft and native_draft):
            _ensure_draft_label(gh_repo)
            try:
                gh("pr", "edit", str(pr_num), "-R", gh_repo, "--add-label", "draft")
            except RuntimeError:
                pass
        pr_url = gh("pr", "view", str(pr_num), "-R", gh_repo, "--json", "url", "-q", ".url").strip()
        return pr_num, pr_url, native_draft

    if want_draft:
        native_draft = True
        try:
            gh("pr", "create", "-R", gh_repo, "--base", "main", "--head", branch, "--draft", "--title", base_title, "--body-file", "-", input_text=body)
        except RuntimeError as exc:
            msg = str(exc).lower()
            if any(tok in msg for tok in ("draft", "not supported", "422", "unprocessable", "upgrade", "plan")):
                native_draft = False
                gh("pr", "create", "-R", gh_repo, "--base", "main", "--head", branch, "--title", wip_title, "--body-file", "-", input_text=body)
            else:
                raise
    else:
        native_draft = False
        gh("pr", "create", "-R", gh_repo, "--base", "main", "--head", branch, "--title", wip_title, "--body-file", "-", input_text=body)

    created = json.loads(gh("pr", "list", "-R", gh_repo, "--head", branch, "--state", "open", "--json", "number,url"))
    pr_num = int(created[0]["number"])
    pr_url = str(created[0]["url"])
    if not (want_draft and native_draft):
        _ensure_draft_label(gh_repo)
        try:
            gh("pr", "edit", str(pr_num), "-R", gh_repo, "--add-label", "draft")
        except RuntimeError:
            pass
    return pr_num, pr_url, native_draft


def build_blind_proof_prompt(
    *,
    repo_dir: Path,
    meta: dict[str, object],
    issue_num: int,
    issue_body: str,
    base_sha: str,
    test_commit: str,
    cand_head: str,
    test_dir: str,
    protected_paths: list[str],
    verify_log: str,
    capture_dir: Path,
) -> str:
    """Build sanitized, self-contained Blind Proof context (NO builder logs, NO OAuth creds)."""
    sections = [
        "You are the Blind Cross-Vendor Proof reviewer of an AI Software Factory running in a zero-checkout sandbox (no workspace clone is expected). "
        "All repository files relevant to this change, the full Issue specification, the Clean-Runner verification logs, and the git diff are provided inline below. "
        "Do NOT return PARTIAL solely because the local workspace is empty — judge strictly from the verified evidence provided below.",
        f"## Issue #{issue_num}: {meta.get('issue_title', '')}\n\n{issue_body.strip() or '(no issue body)'}",
        (
            "## Clean-Runner Verification Receipt (`make install && make verify` -> EXIT 0)\n"
            f"- **Protected Paths Check**: `0` modified among `{', '.join(protected_paths) or 'none'}`\n"
            f"- **Verification Output (tail)**:\n```\n{verify_log[-10_000:] or '(no output)'}\n```"
        ),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        wt_cand = Path(tmp) / "cand"
        git(repo_dir, "worktree", "add", "--detach", str(wt_cand), cand_head)
        try:
            tracked = [ln for ln in git(wt_cand, "ls-files").stdout.splitlines() if ln.strip()]
            if tracked:
                preview = "\n".join(tracked[:250])
                if len(tracked) > 250:
                    preview += f"\n... ({len(tracked) - 250} more tracked files)"
                sections.append(f"## Repository Tracked Files\n```\n{preview}\n```")

            spec_budget = 60_000
            for sid in re.findall(r"(?:SVC|SCR)-\d{3}", str(meta.get("slice_specs", ""))):
                for sp in sorted((wt_cand / "docs" / "specs").glob(f"*/{sid}-*.md")):
                    if spec_budget <= 0:
                        break
                    spec_text = sp.read_text(encoding="utf-8")
                    if len(spec_text) > spec_budget:
                        spec_text = spec_text[:spec_budget] + "\n\n...[truncated; see Implementation diff]..."
                    spec_budget -= len(spec_text)
                    sections.append(f"## Spec {sid} ({sp.relative_to(wt_cand)})\n\n{spec_text}")
            if test_commit != base_sha:
                for rel in git(repo_dir, "diff", "--name-only", base_sha, test_commit, "--", test_dir).stdout.split():
                    sections.append(f"## Frozen test `{rel}`\n\n```\n{git(repo_dir, 'show', f'{test_commit}:{rel}').stdout}```")

            diff = git(
                repo_dir,
                "diff",
                "--unified=5",
                test_commit,
                cand_head,
                "--",
                ".",
                ":(exclude)uv.lock",
                ":(exclude)pnpm-lock.yaml",
                f":(exclude){test_dir}/",
            ).stdout
            sections.append(f"## Implementation diff\n\n```diff\n{diff}```")

            ref_candidates = [".github/workflows/factory.md", ".github/workflows/plan.md", ".github/workflows/fix.md"]
            for link in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", diff):
                cleaned = link.strip().lstrip("./")
                if cleaned and "://" not in cleaned and not cleaned.startswith("mailto:"):
                    ref_candidates.append(cleaned)
            seen_refs: set[str] = set()
            included_refs = 0
            wt_root = wt_cand.resolve()
            for rel_ref in ref_candidates:
                if rel_ref in seen_refs or included_refs >= 6:
                    continue
                seen_refs.add(rel_ref)
                target = (wt_root / rel_ref).resolve()
                try:
                    target.relative_to(wt_root)
                except ValueError:
                    continue
                if target.is_file():
                    content = redact_secrets(target.read_text(encoding="utf-8", errors="replace")[:5000])
                    sections.append(f"## Referenced File `{rel_ref}`\n\n```\n{content}\n```")
                    included_refs += 1
        finally:
            git(repo_dir, "worktree", "remove", "--force", str(wt_cand), check=False)

    manifest = capture_dir / "capture-manifest.json"
    if manifest.is_file():
        sections.append(f"## Capture manifest\n\n```json\n{manifest.read_text(encoding='utf-8')}\n```")
    if capture_dir.is_dir():
        for log_path in sorted(capture_dir.glob("*.log"))[:5]:
            tail = redact_secrets(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
            sections.append(f"## Capture Log `{log_path.name}` (tail)\n\n```\n{tail}\n```")

    answer_format = (
        "## Answer format\nReply with ONE JSON object and nothing else:\n"
        '{"verdict": "PASS|FAIL|PARTIAL", "summary": "<= 600 chars", '
        '"findings": [{"severity": "critical|major|minor|info", "file_line": "path:line", "message": "..."}]}'
    )
    body_prompt = "\n\n".join(sections)
    budget = PROMPT_CHAR_LIMIT - len(answer_format) - 120
    if len(body_prompt) > budget:
        body_prompt = body_prompt[:budget] + "\n\n[truncated: reply PARTIAL if insufficient]"
    return f"{body_prompt}\n\n{answer_format}"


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
        issue_num = int(args.issue_number or 0)
        if issue_num:
            gh("label", "create", "factory:queued", "-R", gh_repo, "--color", "FBCA04", "--description", "Queued awaiting AI quota reset", "--force")
            gh("issue", "edit", str(issue_num), "-R", gh_repo, "--add-label", "factory:queued")
            gh("issue", "comment", str(issue_num), "-R", gh_repo, "--body", "All runner AI quotas are temporarily exhausted (`factory:queued`). The hourly schedule will resume automatically once any quota resets.")
        write_outputs({"need_proof": "false"})
        return 0

    meta = json.loads((in_dir / "build-meta.json").read_text(encoding="utf-8"))
    mode = str(meta.get("mode", "build"))
    base_sha, test_commit, cand_head = meta["base_sha"], meta["test_commit"], meta["cand_head"]
    issue_num, branch = int(meta.get("issue_number") or 0), str(meta["branch"])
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

    if mode == "build" and test_commit != base_sha:
        diff_test_phase = git(repo_dir, "diff", "--name-only", base_sha, test_commit, "--", ".", f":(exclude){test_dir}/").stdout.strip()
        if diff_test_phase:
            raise SystemExit(f"test_commit changed files outside {test_dir}/: {diff_test_phase}")
        diff_frozen = git(repo_dir, "diff", "--name-only", test_commit, cand_head, "--", test_dir).stdout.strip()
        if diff_frozen:
            raise SystemExit(f"implementer modified frozen tests: {diff_frozen}")

    # Clean verify (RED -> GREEN on fresh build with frozen tests; GREEN always on cand_head)
    with tempfile.TemporaryDirectory() as tmp:
        if mode == "build" and not meta.get("proof_repairs") and test_commit != base_sha:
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
            v_green = run(["/bin/bash", "-euo", "pipefail", "-c", "make install && make verify"], cwd=wt_green)
        finally:
            git(repo_dir, "worktree", "remove", "--force", str(wt_green), check=False)

    basic = base64.b64encode(f"x-access-token:{gh_token}".encode("utf-8")).decode("ascii")
    git(
        repo_dir,
        "-c", "core.hooksPath=/dev/null",
        "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}",
        "push", "--force", f"https://github.com/{gh_repo}.git", f"{cand_head}:refs/heads/{branch}",
    )

    closes_line = f"Closes #{issue_num}\n\n" if issue_num else ""
    auto_plan_path = in_dir / "auto-plan.md"
    auto_plan_md = auto_plan_path.read_text(encoding="utf-8").strip() if auto_plan_path.is_file() else ""
    if auto_plan_md and issue_num:
        _post_plan_comment(
            gh_repo,
            issue_num,
            auto_plan_md,
            str(meta.get("auto_plan_model") or "unknown"),
            str(meta.get("auto_plan_vendor") or "unknown"),
            "Auto-Plan (`auto_mode: full`)",
            hide_older=bool(meta.get("plan_hide_older_comments", True)),
        )
    planner_row = (
        f"| Planner | `{meta['auto_plan_model']}` (`{meta.get('auto_plan_vendor', 'unknown')}`) |\n"
        if meta.get("auto_plan_model")
        else ""
    )
    compact_meta = {k: v for k, v in meta.items() if k != "issue_body"}
    body = (
        f"Automated Mission for #{issue_num or meta.get('pr_number', 0)} ({meta.get('slice_specs') or 'mission'}) by `technoob-factory/.github`.\n\n"
        f"| Field | Value |\n| --- | --- |\n"
        f"{planner_row}"
        f"| Builder | `{meta['builder_model']}` (`{meta['builder_vendor']}` / `{meta.get('builder_tier', 'executor')}`) |\n"
        f"| Base SHA | `{base_sha}` |\n"
        f"| Test Commit | `{test_commit}` |\n"
        f"| Candidate SHA | `{cand_head}` |\n"
        f"| Proof Repair Loop | `{meta.get('proof_repairs', 0)}/{meta.get('max_proof_repairs', 2)}` |\n"
        f"| Clean Verify | `{'RED -> GREEN PASS' if test_commit != base_sha else 'GREEN PASS'}` |\n\n"
        f"{closes_line}"
        f"<!-- factory-build-meta: {json.dumps(compact_meta, separators=(',', ':'))} -->\n"
    )
    clean_title = f"feat({meta.get('slice_specs') or 'mission'}): factory mission for #{issue_num or meta.get('pr_number', 0)}"
    existing_list = json.loads(gh("pr", "list", "-R", gh_repo, "--head", branch, "--state", "open", "--json", "number,url,isDraft,title"))
    existing_pr = existing_list[0] if existing_list else None
    pr_num, pr_url, native_draft = ensure_pr_wip(
        gh_repo, existing_pr, branch, clean_title, body, want_draft=bool(meta.get("want_draft", False))
    )

    try:
        gh("workflow", "run", "ci.yml", "-R", gh_repo, "--ref", branch)
    except RuntimeError as exc:
        print(f"::warning::ci.yml dispatch warning: {exc}")

    issue_body_text = str(meta.get("issue_body") or "").strip()
    if not issue_body_text and issue_num:
        try:
            issue_body_text = sanitize_text(gh("issue", "view", str(issue_num), "-R", gh_repo, "--json", "body", "-q", ".body"))
        except RuntimeError:
            issue_body_text = ""

    verify_log = redact_secrets(((v_green.stdout or "") + "\n" + (v_green.stderr or "")).strip())
    prompt = build_blind_proof_prompt(
        repo_dir=repo_dir,
        meta=meta,
        issue_num=issue_num,
        issue_body=issue_body_text,
        base_sha=base_sha,
        test_commit=test_commit,
        cand_head=cand_head,
        test_dir=test_dir,
        protected_paths=protected_paths,
        verify_log=verify_log,
        capture_dir=in_dir / "capture-evidence",
    )
    manifest = in_dir / "capture-evidence" / "capture-manifest.json"

    meta["pr_number"] = pr_num
    meta["pr_url"] = pr_url
    meta["native_draft"] = native_draft
    (out_dir / "prompt.md").write_text(prompt, encoding="utf-8")
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    if issue_num:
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
    builder_model = str(meta["builder_model"]).strip()
    builder_effort = str(meta.get("builder_effort", "high")).strip().lower()
    prompt_text = (in_dir / "prompt.md").read_text(encoding="utf-8")

    all_flagships = discover_routes("review")
    cross_routes, same_fallback_routes = select_proof_routes(all_flagships, builder_vendor, builder_model, builder_effort)

    work_dir = Path("/tmp/blind-proof")
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    exhausted: set[str] = set()

    # Tier 1: Cross-Vendor Flagship (scrub builder vendor auth while running cross-vendor)
    saved_env: dict[str, str] = {}
    scrub_keys: tuple[str, ...] = ()
    if builder_vendor == "openai":
        scrub_keys = ("OPENAI_API_KEY",)
    elif builder_vendor == "anthropic":
        scrub_keys = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
    elif builder_vendor == "google":
        scrub_keys = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    for k in scrub_keys:
        if k in os.environ:
            saved_env[k] = os.environ.pop(k)

    route: dict[str, str] | None = None
    answer = ""
    same_vendor_fallback = False
    if cross_routes:
        route, answer = run_with_waterfall(cross_routes, exhausted, prompt_text, work_dir, None, out_dir, "blind-proof", readonly=True)

    # Restore env for Tier 2 Same-Vendor Tier Fallback (only if all cross-vendor quotas are exhausted)
    for k, v in saved_env.items():
        os.environ[k] = v

    if route is None and same_fallback_routes:
        same_vendor_fallback = True
        print("factory: cross-vendor quotas exhausted; trying Same-Vendor Tier Fallback (Flagship reviewer)...", flush=True)
        route, answer = run_with_waterfall(same_fallback_routes, exhausted, prompt_text, work_dir, None, out_dir, "blind-proof-fallback", readonly=True)

    if route is None:
        (out_dir / "status.txt").write_text("quota_queued", encoding="utf-8")
        (out_dir / "answer.txt").write_text("", encoding="utf-8")
        (out_dir / "proof-engine.json").write_text("{}", encoding="utf-8")
        redact_directory(out_dir)
        return 0

    proof_vendor = f"{route['vendor']}-tier-fallback" if same_vendor_fallback else route["vendor"]
    (out_dir / "status.txt").write_text("ok", encoding="utf-8")
    (out_dir / "answer.txt").write_text(redact_secrets(answer), encoding="utf-8")
    (out_dir / "proof-engine.json").write_text(
        json.dumps({
            "proof_model": route["model"],
            "proof_vendor": proof_vendor,
            "raw_vendor": route["vendor"],
            "same_vendor_fallback": same_vendor_fallback,
        }),
        encoding="utf-8",
    )
    redact_directory(out_dir)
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
            if isinstance(obj, dict) and str(obj.get("verdict", "")).upper() in VERDICTS:
                data = obj
                break
            idx = end
        except json.JSONDecodeError:
            idx = pos + 1
    if data is None:
        prose = text.split("\nOpenAI Codex v", 1)[0].strip()
        if not prose:
            raise ValueError("no JSON verdict object found in proof output")
        # Fail closed: never grant PASS on unstructured prose missing JSON.
        verdict = "PARTIAL" if re.match(r"^\s*(?:\*\*|#+\s*)?PARTIAL\b", prose, re.I) else "FAIL"
        blocks = [b.strip() for b in re.split(r"\n(?=(?:\d+\.\s+|-\s+\*\*))", prose) if b.strip()]
        summary = (blocks[0] if blocks else prose)[:600]
        findings: list[dict[str, str]] = []
        for item in blocks[1:]:
            fl = "-:0"
            m_path = re.search(r"`([^\s`]+?(?::\d+(?:[-:]\d+)?)?)`", item)
            if m_path:
                cand_fl = m_path.group(1) if ":" in m_path.group(1) else f"{m_path.group(1)}:1"
                if FILE_LINE_RE.match(cand_fl):
                    fl = cand_fl[:300]
            findings.append({
                "severity": "major",
                "file_line": fl,
                "message": re.sub(r"\s+", " ", item)[:2000],
            })
        if not findings:
            findings.append({"severity": "major", "file_line": "-:0", "message": prose[:2000]})
        return {"verdict": verdict, "summary": summary, "findings": findings[:200]}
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


def _promote_pr_ready(gh_repo: str, pr_num: int, pr_title: str, is_draft: bool) -> None:
    if is_draft:
        try:
            gh("pr", "ready", str(pr_num), "-R", gh_repo)
        except RuntimeError as exc:
            print(f"::notice::gh pr ready skipped (GITHUB_TOKEN GraphQL integration limit): {exc}")
    clean_title = _strip_draft_prefix(pr_title)
    if clean_title != pr_title.strip():
        gh("pr", "edit", str(pr_num), "-R", gh_repo, "--title", clean_title)
    try:
        gh("pr", "edit", str(pr_num), "-R", gh_repo, "--remove-label", "draft")
    except RuntimeError:
        pass
    try:
        gh("pr", "edit", str(pr_num), "-R", gh_repo, "--add-reviewer", "wasawaz")
    except RuntimeError:
        pass


def _handle_sync_merge(gh_repo: str, pr_num: int) -> int:
    pr = json.loads(gh("pr", "view", str(pr_num), "-R", gh_repo, "--json", "number,url,title,body,mergedAt,mergeCommit,headRefOid"))
    if not pr.get("mergedAt"):
        print(f"sync-merge: PR #{pr_num} is not merged; skipping")
        return 0
    merge_oid = str((pr.get("mergeCommit") or {}).get("oid") or "")
    final_sha = merge_oid if SHA_RE.match(merge_oid) else str(pr.get("headRefOid") or "")
    body = str(pr.get("body") or "")
    meta = None
    m = re.search(r"<!-- factory-build-meta: (\{.*?\}) -->", body)
    if m:
        meta = json.loads(m.group(1))
    issue_num = int(meta["issue_number"]) if meta and meta.get("issue_number") else 0
    if not issue_num:
        m_close = re.search(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b", body)
        if m_close:
            issue_num = int(m_close.group(1))

    if issue_num:
        try:
            issue_json = json.loads(gh("api", f"repos/{gh_repo}/issues/{issue_num}"))
            if "pull_request" not in issue_json and str(issue_json.get("state", "")).lower() == "open":
                gh("issue", "close", str(issue_num), "-R", gh_repo, "--comment", f"Merged by human via #{pr_num} (`{final_sha}`).")
            for lbl in ("factory:queued", "factory:run"):
                try:
                    gh("issue", "edit", str(issue_num), "-R", gh_repo, "--remove-label", lbl)
                except RuntimeError:
                    pass
        except RuntimeError:
            pass

    add_reaction(gh_repo, issue_number=pr_num, content="rocket")
    if meta and issue_num:
        post_ingest(
            repo=gh_repo,
            issue_number=issue_num,
            issue_title=str(meta.get("issue_title") or pr.get("title") or f"Issue #{issue_num}"),
            oracle=str(meta.get("oracle", "atlas")),
            stage="merge",
            status="merged",
            head_sha=final_sha,
            pr_url=str(pr.get("url") or f"https://github.com/{gh_repo}/pull/{pr_num}"),
            proof_verdict="PASS",
            builder_model=str(meta.get("builder_model", "unknown")),
            builder_vendor=str(meta.get("builder_vendor", "unknown")),
            proof_model="human-merge",
            proof_vendor="cross-vendor",
        )
    append_step_summary(
        f"## 🚀 Factory PR Merged Sync\n\n"
        f"- **PR**: #{pr_num}\n- **Linked Issue**: #{issue_num or '-'}\n- **Merge SHA**: `{final_sha}`\n"
    )
    return 0


def cmd_safe_outputs(args: argparse.Namespace) -> int:
    assert_clean_runner()
    gh_repo = os.environ["GH_REPO"]
    mode = str(args.mode or "build")

    if mode == "sync-merge":
        return _handle_sync_merge(gh_repo, int(args.pr_number))

    in_dir = Path(args.in_dir).resolve()
    if mode == "plan":
        meta_path = in_dir / "plan-meta.json"
        if not meta_path.is_file():
            issue_num = int(args.issue_number or 0)
            if issue_num:
                gh("issue", "comment", str(issue_num), "-R", gh_repo, "--body", "All runner AI quotas are temporarily exhausted during `/plan`; please retry later.")
            return 0
        pmeta = json.loads(meta_path.read_text(encoding="utf-8"))
        issue_num = int(pmeta["issue_number"])
        plan_md = redact_secrets((in_dir / "plan.md").read_text(encoding="utf-8")).strip()
        _post_plan_comment(
            gh_repo,
            issue_num,
            plan_md,
            str(pmeta["model"]),
            str(pmeta["vendor"]),
            "read-only inspection",
            hide_older=bool(pmeta.get("hide_older_comments", True)),
        )
        if pmeta.get("comment_id"):
            add_reaction(gh_repo, comment_id=int(pmeta["comment_id"]), content="hooray")
        else:
            add_reaction(gh_repo, issue_number=issue_num, content="hooray")
        append_step_summary(
            f"## 🧠 Plan Complete\n\n| Field | Value |\n| --- | --- |\n"
            f"| Issue | #{issue_num} |\n| Planner | `{pmeta['model']}` (`{pmeta['vendor']}`) |\n| Mode | Read-only `/plan` |\n"
        )
        return 0

    raw_dir = Path(args.raw_dir).resolve()
    meta = json.loads((in_dir / "meta.json").read_text(encoding="utf-8"))
    issue_num = int(meta.get("issue_number") or 0)
    pr_num = int(meta["pr_number"])
    pr_url = str(meta["pr_url"])
    cand_head = str(meta["cand_head"])

    status_txt = (raw_dir / "status.txt").read_text(encoding="utf-8").strip()
    if status_txt == "quota_queued":
        if issue_num:
            gh("label", "create", "factory:queued", "-R", gh_repo, "--color", "FBCA04", "--description", "Queued awaiting AI quota reset", "--force")
            gh("issue", "edit", str(issue_num), "-R", gh_repo, "--add-label", "factory:queued")
        gh("pr", "comment", str(pr_num), "-R", gh_repo, "--body", "Blind Proof queued (`factory:queued`) until a reviewer quota resets.")
        return 0

    eng = json.loads((raw_dir / "proof-engine.json").read_text(encoding="utf-8"))
    proof_model = str(eng["proof_model"])
    proof_vendor = str(eng["proof_vendor"]).lower()
    raw_vendor = str(eng.get("raw_vendor") or proof_vendor).lower()
    same_vendor_fallback = bool(eng.get("same_vendor_fallback"))
    if raw_vendor == str(meta["builder_vendor"]).lower() and not same_vendor_fallback:
        raise SystemExit(f"same-vendor proof forbidden without tier fallback: {proof_vendor}")

    parsed = parse_verdict((raw_dir / "answer.txt").read_text(encoding="utf-8"))
    verdict = str(parsed["verdict"])
    icon = {"PASS": "✅", "FAIL": "❌", "PARTIAL": "⚠️"}[verdict]
    repairs = int(meta.get("proof_repairs") or 0)
    max_repairs = int(meta.get("max_proof_repairs") if meta.get("max_proof_repairs") is not None else 2)
    want_draft = bool(meta.get("want_draft", False))

    if verdict != "PASS":
        will_loop = meta.get("mode", "build") == "build" and repairs < max_repairs
        pr_state_label = f"Draft PR — Auto-Repair Pass {repairs + 1}/{max_repairs} Dispatched" if will_loop else "Draft PR — Stopped at Repair Cap (awaiting `/fix`)"
    elif want_draft:
        pr_state_label = "Draft PR — Proof PASS (explicit `draft: true`)"
    else:
        pr_state_label = "Ready for Human Merge (NO auto-merge)"

    comment_lines = [
        "<!-- factory-proof-verdict -->",
        f"## Blind Proof Verdict: {verdict} {icon}",
        "",
    ]
    if same_vendor_fallback:
        comment_lines.extend([
            f"> ⚠️ **Same-Vendor Quota Fallback**: Cross-vendor quotas were exhausted; verified by higher-tier flagship reviewer (`{proof_model}`) against `{meta['builder_model']}`.",
            "",
        ])
    comment_lines.extend([
        "| Field | Value |",
        "| --- | --- |",
        f"| Builder Model | `{meta['builder_model']}` (`{meta['builder_vendor']}` / `{meta.get('builder_tier', 'executor')}`) |",
        f"| Proof Model | `{proof_model}` (`{proof_vendor}`) |",
        f"| Candidate SHA | `{cand_head}` |",
        f"| PR Status | {pr_state_label} |",
        "",
        f"**Summary**: {parsed['summary']}",
    ])
    if parsed["findings"]:
        comment_lines.extend(["", "### Findings", ""])
        for f in parsed["findings"]:
            comment_lines.append(f"- **[{f['severity']}]** `{f['file_line']}` — {f['message']}")

    pr_info = json.loads(gh("pr", "view", str(pr_num), "-R", gh_repo, "--json", "title,body,isDraft,comments"))
    if meta.get("hide_older_comments", True):
        minimize_older_comments(gh_repo, pr_num, "<!-- factory-proof-verdict -->", keep_body_substring=cand_head)
    already_commented = any(
        "<!-- factory-proof-verdict -->" in (c.get("body") or "") and cand_head in (c.get("body") or "")
        for c in (pr_info.get("comments") or [])
    )
    if not already_commented:
        gh("pr", "comment", str(pr_num), "-R", gh_repo, "--body-file", "-", input_text=_truncate_github_comment("\n".join(comment_lines) + "\n"))

    if issue_num:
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
        if meta.get("mode", "build") == "build" and repairs < max_repairs and issue_num:
            gh("workflow", "run", "factory.yml", "-R", gh_repo, "--ref", "main", "-f", f"issue_number={issue_num}", "-f", "mode=build-only")
            print(f"factory: proof verdict {verdict}; triggered automatic repair pass {repairs + 1}/{max_repairs}")
        else:
            print(f"factory: proof verdict {verdict}; keeping PR #{pr_num} in Draft/WIP awaiting /fix")
        append_step_summary(
            f"## {icon} Blind Proof Verdict: {verdict}\n\n| Field | Value |\n| --- | --- |\n"
            f"| PR | #{pr_num} |\n| Builder | `{meta['builder_model']}` |\n| Proof | `{proof_model}` (`{proof_vendor}`) |\n| Action | {pr_state_label} |\n"
        )
        return 0

    # Wait for CI `verify` check run on cand_head before marking Ready for Human Merge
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
        if issue_num:
            post_ingest(
                repo=gh_repo,
                issue_number=issue_num,
                issue_title=str(meta.get("issue_title", f"Issue #{issue_num}")),
                oracle=str(meta.get("oracle", "atlas")),
                stage="proof",
                status="blocked",
                head_sha=cand_head,
                pr_url=pr_url,
                proof_verdict="FAIL",
                builder_model=str(meta["builder_model"]),
                builder_vendor=str(meta["builder_vendor"]),
                proof_model=proof_model,
                proof_vendor=proof_vendor,
            )
        raise SystemExit(f"refusing Ready promotion: CI verify on {cand_head} is {verify_state}")

    if not want_draft:
        _promote_pr_ready(gh_repo, pr_num, str(pr_info.get("title") or ""), bool(pr_info.get("isDraft")))

    if issue_num:
        for lbl in ("factory:queued", "factory:run"):
            try:
                gh("issue", "edit", str(issue_num), "-R", gh_repo, "--remove-label", lbl)
            except RuntimeError:
                pass
    if meta.get("comment_id"):
        add_reaction(gh_repo, comment_id=int(meta["comment_id"]), content="hooray")
    elif issue_num:
        add_reaction(gh_repo, issue_number=issue_num, content="hooray")

    append_step_summary(
        f"## 🎉 PR Ready for Review (Awaiting Human Merge)\n\n"
        f"| Field | Value |\n| --- | --- |\n"
        f"| PR | #{pr_num} ({pr_url}) |\n"
        f"| Linked Issue | #{issue_num or '-'} |\n"
        f"| Builder | `{meta['builder_model']}` (`{meta['builder_vendor']}` / `{meta.get('builder_tier', 'executor')}`) |\n"
        f"| Blind Proof | `{proof_model}` (`{proof_vendor}`) — **PASS** |\n"
        f"| CI Verify | `SUCCESS` |\n"
        f"| State | **{pr_state_label}** |\n"
    )
    print(f"factory: PR #{pr_num} verified PASS and left open for human merge")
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


def cmd_redact(args: argparse.Namespace) -> int:
    count = redact_directory(Path(args.dir).resolve())
    print(f"redact: scrubbed {count} file(s)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("assert-agent-runner")

    p_act = sub.add_parser("activate")
    p_act.add_argument("--repo-dir", required=True)
    p_act.add_argument("--out-dir", required=True)
    p_act.add_argument("--event-name", default="")
    p_act.add_argument("--issue-number", default="")
    p_act.add_argument("--mode", default="")
    p_act.add_argument("--draft", default="")

    p_agent = sub.add_parser("agent")
    p_agent.add_argument("--repo-dir", required=True)
    p_agent.add_argument("--mission-json", required=True)
    p_agent.add_argument("--out-dir", required=True)

    p_verify = sub.add_parser("verify-and-open-pr")
    p_verify.add_argument("--repo-dir", required=True)
    p_verify.add_argument("--in-dir", required=True)
    p_verify.add_argument("--out-dir", required=True)
    p_verify.add_argument("--build-status", required=True)
    p_verify.add_argument("--issue-number", default="")

    p_proof = sub.add_parser("blind-proof")
    p_proof.add_argument("--in-dir", required=True)
    p_proof.add_argument("--out-dir", required=True)

    p_safe = sub.add_parser("safe-outputs")
    p_safe.add_argument("--mode", default="build")
    p_safe.add_argument("--in-dir", default="")
    p_safe.add_argument("--raw-dir", default="")
    p_safe.add_argument("--issue-number", default="")
    p_safe.add_argument("--pr-number", default="")

    p_red = sub.add_parser("redact")
    p_red.add_argument("--dir", required=True)

    args = parser.parse_args()
    if args.cmd == "assert-agent-runner":
        return cmd_assert_agent_runner()
    if args.cmd == "activate":
        return cmd_activate(args)
    if args.cmd == "agent":
        return cmd_agent(args)
    if args.cmd == "verify-and-open-pr":
        return cmd_verify_and_open_pr(args)
    if args.cmd == "blind-proof":
        return cmd_blind_proof(args)
    if args.cmd == "safe-outputs":
        return cmd_safe_outputs(args)
    if args.cmd == "redact":
        return cmd_redact(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
