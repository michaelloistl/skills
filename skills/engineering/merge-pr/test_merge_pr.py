"""Tests for the merge-pr script. Run: PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s skills/engineering/merge-pr"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("merge-pr")

FAKE_GH = r"""
import json, os, subprocess, sys, urllib.parse

STATE = os.path.join(os.environ["FIX"], "gh.json")
st = json.load(open(STATE))
args = sys.argv[1:]
st["calls"].append(" ".join(args))
assert args[0] == "api", args
method, endpoint, fields, jq, silent, i = None, None, {}, None, False, 1
while i < len(args):
    a = args[i]
    if a == "--paginate": pass
    elif a == "--silent": silent = True
    elif a == "--jq": i += 1; jq = args[i]
    elif a == "-X": i += 1; method = args[i]
    elif a == "-H": i += 1
    elif a in ("-f", "-F"):
        i += 1; k, v = args[i].split("=", 1)
        fields.setdefault(k, []).append(v) if k.endswith("[]") else fields.__setitem__(k, v)
    else: endpoint = a
    i += 1
method = method or ("POST" if fields else "GET")
path, _, query = endpoint.partition("?")
q = dict(urllib.parse.parse_qsl(query))
parts = path.split("/")[3:]
origin = st["origin"]


def die(msg):
    json.dump(st, open(STATE, "w"))
    print(msg, file=sys.stderr)
    sys.exit(1)


def sha(ref):
    out = subprocess.run(["git", "--git-dir", origin, "rev-parse", "--verify", "-q", f"refs/heads/{ref}"],
                         capture_output=True, text=True)
    return out.stdout.strip() or None


def files(p):
    if "files" in st:
        return st["files"]
    out = subprocess.run(["git", "--git-dir", origin, "diff", "--numstat", "-z", "-M", f"{p['base']}...{p['head']}"],
                         capture_output=True, text=True, check=True).stdout.split("\0")
    rows, i = [], 0
    while i < len(out) - 1:
        add, dele, name = out[i].split("\t")
        prev = None
        if not name:
            prev, name, i = out[i + 1], out[i + 2], i + 2
        row = {"filename": name, "additions": int(add) if add != "-" else 0,
               "deletions": int(dele) if dele != "-" else 0, "status": "renamed" if prev else "modified"}
        if prev:
            row["previous_filename"] = prev
        rows.append(row)
        i += 1
    return rows


def commits(p):
    if "commits" in st:
        return st["commits"]
    log = subprocess.run(["git", "--git-dir", origin, "log", "--format=%H %ae", f"{p['base']}..{p['head']}"],
                         capture_output=True, text=True, check=True).stdout.split()
    logins = st.get("logins", {"t@t": "owner"})
    return [{"sha": h, "author": {"login": logins[e]} if e in logins else None} for h, e in zip(log[::2], log[1::2])]


def pull(p):
    return {"number": p["number"], "state": p["state"], "draft": p.get("draft", True), "title": p["title"],
            "body": p["body"], "merged_at": None, "user": {"login": p.get("user", "owner")},
            "html_url": f"https://github.com/acme/app/pull/{p['number']}",
            "base": {"ref": p["base"]}, "head": {"ref": p["head"], "sha": sha(p["head"])}}


out = None
if endpoint == "user":
    out = {"login": st.get("user", "owner")}
elif method == "GET" and parts == []:
    out = {"default_branch": "main"}
elif parts[:1] == ["pulls"] and len(parts) == 2 and method == "GET":
    out = pull(st["pulls"][parts[1]])
elif parts[:1] == ["pulls"] and parts[2:] == ["files"]:
    out = files(st["pulls"][parts[1]])
elif parts[:1] == ["pulls"] and parts[2:] == ["commits"]:
    out = commits(st["pulls"][parts[1]])
elif parts[:2] == ["rules", "branches"]:
    out = st.get("rules", [])
elif parts[:1] == ["branches"] and len(parts) == 2:
    out = {"name": parts[1], "protected": parts[1] in st.get("protection", {})}
elif parts[:1] == ["branches"] and parts[2:] == ["protection"]:
    prot = st.get("protection", {}).get(parts[1]) or die("HTTP 404 Branch not protected")
    if prot == "forbidden":
        die("HTTP 403 Resource not accessible by integration")
    out = prot
elif parts[:1] == ["pulls"] and parts[2:] == ["merge"]:
    st["merged"].append(parts[1])
elif len(parts) == 2 and parts[0] == "issues" and method == "GET":
    i = st["issues"].get(parts[1]) or die(f"HTTP 404 issue {parts[1]}")
    out = i
elif parts[:1] == ["issues"] and parts[2:] == ["comments"] and method == "GET":
    out = [c for c in st["comments"] if c["issue"] == int(parts[1])]
elif parts[:1] == ["issues"] and parts[2:] == ["comments"] and method == "POST":
    c = {"id": 900 + len(st["comments"]), "issue": int(parts[1]), "body": fields["body"],
         "created_at": "2030-01-01T00:00:00Z", "html_url": f"https://github.com/acme/app/pull/{parts[1]}#c"}
    st["comments"].append(c)
    out = c
elif parts[:2] == ["issues", "comments"] and method == "PATCH":
    c = next(c for c in st["comments"] if c["id"] == int(parts[2]))
    c["body"] = fields["body"]
    out = dict(c, html_url=f"https://github.com/acme/app/pull/{c['issue']}#c")
elif parts[:1] == ["labels"] and len(parts) == 2:
    name = urllib.parse.unquote(parts[1])
    if name not in st["labels"]:
        die("HTTP 404 label")
    out = {"name": name}
elif parts == ["labels"] and method == "POST":
    st["labels"].append(fields["name"])
elif parts[:1] == ["issues"] and parts[2:] == ["labels"] and method == "POST":
    for name in fields["labels[]"]:
        if name not in st["labels"]:
            die("HTTP 422 label missing")
        if name not in st["pr_labels"].setdefault(parts[1], []):
            st["pr_labels"][parts[1]].append(name)
elif parts[:1] == ["issues"] and parts[2:3] == ["labels"] and method == "DELETE":
    labels = st["pr_labels"].setdefault(parts[1], [])
    name = urllib.parse.unquote(parts[3])
    if name not in labels:
        die("HTTP 404 label")
    labels.remove(name)
elif parts[:1] == ["commits"] and parts[2:] == ["check-runs"]:
    runs = st["check_runs"].get(parts[1], [])
    out = {"total_count": len(runs), "check_runs": runs}
elif parts[:1] == ["commits"] and parts[2:] == ["status"]:
    statuses = st["statuses"].get(parts[1], [])
    out = {"state": "pending", "total_count": len(statuses), "statuses": statuses}
elif parts == ["activity"]:
    out = st["activity"]
else:
    die(f"unexpected gh {' '.join(args)}")

json.dump(st, open(STATE, "w"))
if out is not None and not silent:
    if jq:
        sys.stdout.write(subprocess.run(["jq", "-rc", jq], input=json.dumps(out), capture_output=True,
                                        text=True, check=True).stdout)
    else:
        print(json.dumps(out))
"""

PR = 20
LONG_AGO = "2001-01-01T00:00:00Z"
LATER = "2099-01-01T00:00:00Z"


class Cli(unittest.TestCase):
    """The script end to end: real git against a bare origin, a fake `gh` holding the PR, its comments, check
    runs and labels."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="merge-pr-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.origin = self.tmp / "origin.git"
        self.repo = self.tmp / "repo"
        (self.tmp / "bin").mkdir()
        gh = self.tmp / "bin" / "gh"
        gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        gh.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}", FIX=str(self.tmp),
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                        GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                        GIT_COMMITTER_DATE="2020-01-01T00:00:00Z")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(self.tmp, "clone", "-q", str(self.origin), str(self.repo))
        self.commit("README", "hello\n", "Start")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "checkout", "-q", "-b", "agent/docs")
        self.head = self.commit("docs.md", "How to export.\n", "Document export")
        self.git(self.repo, "push", "-q", "origin", "agent/docs")
        self.git(self.repo, "checkout", "-q", "main")
        self.state = {
            "origin": str(self.origin), "calls": [], "comments": [], "labels": [], "pr_labels": {},
            "merged": [], "check_runs": {}, "statuses": {}, "activity": [],
            "pulls": {str(PR): {"number": PR, "state": "open", "title": "Document export", "base": "main",
                                "head": "agent/docs", "body": "Refs #7\n\nDocuments the export."}},
            "issues": {"7": {"number": 7, "title": "Export docs", "body": "Write the export docs."}},
        }
        self.save()

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, name, text, message):
        (self.repo / name).write_text(text)
        self.git(self.repo, "add", name)
        self.git(self.repo, "commit", "-q", "-m", message)
        return self.git(self.repo, "rev-parse", "HEAD")

    def save(self):
        (self.tmp / "gh.json").write_text(json.dumps(self.state))

    def load(self):
        self.state = json.loads((self.tmp / "gh.json").read_text())
        return self.state

    def config(self, **keys):
        (self.repo / ".claude").mkdir(exist_ok=True)
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(keys))

    def run_cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.repo, env=self.env, input=stdin,
                              capture_output=True, text=True)

    def verified(self, sha=None, exit=0):
        d = self.repo / ".git" / "drive-spec" / f"merge-pr-{PR}" / "verified"
        d.mkdir(parents=True, exist_ok=True)
        sha = sha or self.head
        (d / f"{sha}.json").write_text(json.dumps({"sha": sha, "exit": exit, "gate": "make test"}))

    def comment(self, body, at=LATER):
        self.state["comments"].append({"id": 100 + len(self.state["comments"]), "issue": PR, "body": body,
                                       "created_at": at})

    def all_green(self):
        self.verified()
        self.comment("review-fix-pr done: 2 findings, 2 fixed, 0 declined.")
        self.comment(f"qa-pr done at {self.head[:12]}: 3 passed, 0 failed, 0 not verified.\n\n### 1. Export — passed")
        self.state["check_runs"][self.head] = [{"id": 1, "name": "test", "status": "completed",
                                                "conclusion": "success"}]
        self.save()

    def gate_comments(self):
        return [c for c in self.load()["comments"] if c["body"].startswith("<!-- merge-gate")]

    def check(self):
        out = self.run_cli("check", str(PR))
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def decide(self, classification):
        text = classification if isinstance(classification, str) else json.dumps(classification)
        return self.run_cli("decide", str(PR), "--classification", "-", stdin=text)


class Check(Cli):
    def test_all_gates_green_on_head_prints_classify_with_the_brief(self):
        self.all_green()
        out = self.check()
        self.assertEqual(out.splitlines()[0], "classify")
        self.assertIn("+How to export.", out)
        self.assertIn("Documents the export.", out)
        self.assertIn("Write the export docs.", out)
        self.assertNotIn("review-fix-pr done", out)
        self.assertNotIn("qa-pr done", out)
        for kind in ("docs", "copy", "tests", "internal-tooling", "flagged-additive"):
            self.assertIn(kind, out)
        self.assertEqual((self.gate_comments(), self.state["pr_labels"].get(str(PR), [])), ([], []))

    def assert_human(self, *names):
        out = self.check()
        self.assertEqual(out.splitlines()[0], "human")
        for name in names:
            self.assertIn(name, out)
        [c] = self.gate_comments()
        self.assertIn(f"head={self.head}", c["body"])
        self.assertIn("tier=human", c["body"])
        for name in names:
            self.assertIn(name, c["body"])
        self.assertEqual(self.state["pr_labels"][str(PR)], ["merge-gate:human"])
        self.assertEqual(self.state["merged"], [])
        return out

    def test_a_missing_verify_verdict_is_human(self):
        self.all_green()
        shutil.rmtree(self.repo / ".git" / "drive-spec")
        self.assert_human("verify: no gate verdict")

    def test_a_verify_verdict_on_another_commit_is_human(self):
        self.all_green()
        shutil.rmtree(self.repo / ".git" / "drive-spec")
        self.verified(sha=self.git(self.repo, "rev-parse", "main"))
        self.assert_human("verify: no gate verdict")

    def test_a_red_verify_verdict_is_human(self):
        self.all_green()
        self.verified(exit=1)
        self.assert_human("verify: red")

    def test_a_missing_review_is_human(self):
        self.all_green()
        self.state["comments"] = [c for c in self.state["comments"] if not c["body"].startswith("review-fix-pr")]
        self.save()
        self.assert_human("review-fix-pr: no `review-fix-pr done` comment")

    def test_a_review_older_than_the_last_push_is_human(self):
        self.all_green()
        self.state["comments"][0]["created_at"] = "2020-06-01T00:00:00Z"
        self.state["activity"] = [{"timestamp": "2020-07-01T00:00:00Z", "after": self.head,
                                   "activity_type": "push"}]
        self.save()
        self.assert_human("review-fix-pr: stale")

    def test_a_review_older_than_the_head_commit_is_human(self):
        self.all_green()
        self.state["comments"][0]["created_at"] = "2019-01-01T00:00:00Z"
        self.save()
        self.assert_human("review-fix-pr: stale")

    def test_a_halted_review_after_a_done_one_is_human(self):
        self.all_green()
        self.comment("review-fix-pr halted: the fix pass went red.")
        self.save()
        self.assert_human("review-fix-pr: halted")

    def test_a_missing_qa_is_human(self):
        self.all_green()
        self.state["comments"] = [c for c in self.state["comments"] if not c["body"].startswith("qa-pr")]
        self.save()
        self.assert_human(f"qa-pr: no `qa-pr done` comment names {self.head[:12]}")

    def test_qa_on_another_commit_is_human(self):
        self.all_green()
        for c in self.state["comments"]:
            c["body"] = c["body"].replace(self.head[:12], "0123456789ab")
        self.save()
        self.assert_human(f"qa-pr: no `qa-pr done` comment names {self.head[:12]}")

    def test_qa_with_a_failed_scenario_is_human(self):
        self.all_green()
        self.comment(f"qa-pr done at {self.head[:12]}: 2 passed, 1 failed, 0 not verified.")
        self.save()
        self.assert_human("qa-pr: 1 failed")

    def test_qa_off_passes_the_qa_gate(self):
        self.all_green()
        self.state["comments"] = [c for c in self.state["comments"] if not c["body"].startswith("qa-pr")]
        self.save()
        self.config(qa=False)
        out = self.check()
        self.assertEqual(out.splitlines()[0], "classify")

    def test_qa_off_with_unverified_behaviour_is_human(self):
        self.all_green()
        self.config(qa=False)
        self.state["pulls"][str(PR)]["body"] += "\n\nUnverified:\n- the export button in Safari\n"
        self.save()
        self.assert_human("qa-pr: QA off, and the PR lists unverified behaviour")

    def test_a_failed_check_run_is_human(self):
        self.all_green()
        self.state["check_runs"][self.head].append({"id": 2, "name": "lint", "status": "completed",
                                                    "conclusion": "failure"})
        self.save()
        self.assert_human("ci: lint failure")

    def test_a_running_check_run_is_human(self):
        self.all_green()
        self.state["check_runs"][self.head].append({"id": 2, "name": "lint", "status": "in_progress",
                                                    "conclusion": None})
        self.save()
        self.assert_human("ci: lint in_progress")

    def test_a_failed_commit_status_is_human(self):
        self.all_green()
        self.state["statuses"][self.head] = [{"context": "deploy", "state": "failure"}]
        self.save()
        self.assert_human("ci: deploy failure")

    def test_a_rerun_check_counts_its_latest_run(self):
        self.all_green()
        self.state["check_runs"][self.head] = [
            {"id": 1, "name": "test", "status": "completed", "conclusion": "failure"},
            {"id": 2, "name": "test", "status": "completed", "conclusion": "success"}]
        self.save()
        self.assertEqual(self.check().splitlines()[0], "classify")

    def test_no_check_runs_passes_on_verify_alone(self):
        self.all_green()
        self.state["check_runs"] = {}
        self.save()
        self.assertEqual(self.check().splitlines()[0], "classify")

    def test_every_missing_gate_is_named(self):
        self.assert_human("verify:", "review-fix-pr:", "qa-pr:")

    def test_a_pr_not_into_base_is_refused_without_a_label(self):
        self.all_green()
        self.state["pulls"][str(PR)]["base"] = "agent/local-spec-10-x"
        self.save()
        out = self.run_cli("check", str(PR))
        self.assertEqual(out.returncode, 2)
        self.assertIn("targets agent/local-spec-10-x, not main", out.stderr)
        self.assertEqual((self.gate_comments(), self.state["pr_labels"]), ([], {}))

    def test_base_comes_from_config(self):
        self.all_green()
        self.config(baseBranch="develop")
        out = self.run_cli("check", str(PR))
        self.assertEqual(out.returncode, 2)
        self.assertIn("targets main, not develop", out.stderr)


class Rules(Cli):
    """The fixed rules that force `human` before the classifier runs."""

    def change(self, files, message="Change", email=None):
        """Commit `files` ({path: text, or None to delete, or (old, new) to rename}) on the PR branch and push."""
        self.git(self.repo, "checkout", "-q", "agent/docs")
        for path, text in files.items():
            if isinstance(text, tuple):
                (self.repo / text[1]).parent.mkdir(parents=True, exist_ok=True)
                self.git(self.repo, "mv", text[0], text[1])
            elif text is None:
                self.git(self.repo, "rm", "-q", path)
            else:
                (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / path).write_text(text)
                self.git(self.repo, "add", path)
        env = dict(self.env, GIT_AUTHOR_EMAIL=email) if email else self.env
        subprocess.run(["git", "commit", "-q", "-m", message], cwd=self.repo, env=env, check=True)
        self.head = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "push", "-q", "origin", "agent/docs")
        self.git(self.repo, "checkout", "-q", "main")

    def human(self, *reasons):
        self.all_green()
        out = self.check()
        self.assertEqual(out.splitlines()[0], "human", out)
        self.assertNotIn("classify", out)
        [c] = self.gate_comments()
        self.assertIn("tier=human", c["body"])
        for reason in reasons:
            self.assertIn(reason, out)
            self.assertIn(reason, c["body"])
        self.assertEqual(self.state["pr_labels"][str(PR)], ["merge-gate:human"])
        decided = self.decide({"tier": "auto", "kind": "docs", "reason": "r"})
        self.assertEqual(decided.returncode, 2, "a rule's human is not open to the classifier")
        return out

    def classifies(self):
        self.all_green()
        out = self.check()
        self.assertEqual(out.splitlines()[0], "classify", out)
        self.assertEqual(self.gate_comments(), [])

    # trusted authors

    def test_trusted_authors_default_to_the_gh_user(self):
        self.classifies()

    def test_an_untrusted_pr_author_is_human(self):
        self.state["pulls"][str(PR)]["user"] = "stranger"
        self.save()
        self.human("authors: PR author `stranger` is not a trusted author")

    def test_an_untrusted_commit_author_is_human(self):
        self.state["logins"] = {"t@t": "owner", "x@x": "stranger"}
        self.save()
        self.change({"docs.md": "More.\n"}, email="x@x")
        self.human("authors: commit", "by `stranger` is not a trusted author")

    def test_a_commit_author_with_no_account_is_human(self):
        self.change({"docs.md": "More.\n"}, email="nobody@x")
        self.human("authors: commit", "has no GitHub account")

    def test_trusted_authors_come_from_config(self):
        self.state["pulls"][str(PR)]["user"] = "agent-bot"
        self.state["logins"] = {"t@t": "owner", "b@b": "agent-bot"}
        self.save()
        self.change({"docs.md": "More.\n"}, email="b@b")
        self.config(trustedAuthors=["owner", "agent-bot"])
        self.classifies()

    def test_the_gh_user_is_not_trusted_once_config_names_others(self):
        self.config(trustedAuthors=["agent-bot"])
        self.human("authors: PR author `owner` is not a trusted author")

    def test_more_commits_than_github_lists_is_human(self):
        self.state["commits"] = [{"sha": f"{n:040x}", "author": {"login": "owner"}} for n in range(250)]
        self.save()
        self.human("authors: 250 commits or more")

    # human paths

    def test_each_built_in_human_path_is_human(self):
        paths = (".github/workflows/ci.yml", ".claude/drive-spec.json", ".claude/settings.json",
                     "CLAUDE.md", "AGENTS.md", "pkg/AGENTS.md", "package.json", "web/package-lock.json",
                     "yarn.lock", "pnpm-lock.yaml", "Gemfile", "Gemfile.lock", "pyproject.toml",
                     "requirements.txt", "poetry.lock", "uv.lock", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock",
                     "Package.swift", "Package.resolved", "composer.json", "db/migrate/20300101_add.rb",
                     "app/migrations/0002_x.py", "db/schema.rb", "db/structure.sql", "prisma/schema.prisma")
        for path in paths:
            self.change({path: "x\n"})
        out = self.human("paths: ")
        line = next(x for x in out.splitlines() if x.startswith("- paths: "))
        for path in paths:
            self.assertIn(f"`{path}`", line)

    def test_a_deleted_human_path_is_human(self):
        self.git(self.repo, "checkout", "-q", "agent/docs")
        self.commit("AGENTS.md", "Rules.\n", "Add AGENTS")
        self.git(self.repo, "checkout", "-q", "main")
        self.git(self.repo, "merge", "-q", "agent/docs")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.change({"AGENTS.md": None})
        self.human("paths: `AGENTS.md`")

    def test_a_file_renamed_out_of_a_human_path_is_human(self):
        self.git(self.repo, "checkout", "-q", "main")
        self.commit("CLAUDE.md", "Rules for agents, long enough to count as a rename.\n", "Add CLAUDE")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "checkout", "-q", "agent/docs")
        self.git(self.repo, "merge", "-q", "main")
        self.git(self.repo, "push", "-q", "origin", "agent/docs")
        self.git(self.repo, "checkout", "-q", "main")
        self.change({"CLAUDE.md": ("CLAUDE.md", "notes/agents.md")})
        self.human("paths: `CLAUDE.md`")

    def test_a_look_alike_path_is_not_human(self):
        self.change({"docs/package.json.md": "x\n", "src/CLAUDE.md.bak": "x\n", "my.claude/x": "x\n",
                     "workflows/ci.yml": "x\n"})
        self.classifies()

    def test_configured_human_paths_add_to_the_built_ins(self):
        self.config(humanPaths=["app/billing/", "*.tf", "config/deploy.yml"])
        self.change({"app/billing/charge.rb": "x\n", "infra/main.tf": "x\n", "config/deploy.yml": "x\n",
                     "CLAUDE.md": "x\n"})
        self.human("`app/billing/charge.rb` matches `app/billing/`", "`infra/main.tf` matches `*.tf`",
                   "`config/deploy.yml` matches `config/deploy.yml`", "`CLAUDE.md`")

    def test_configured_human_paths_do_not_touch_other_files(self):
        self.config(humanPaths=["app/billing/"])
        self.change({"app/billing.md": "x\n"})
        self.classifies()

    def test_more_files_than_github_lists_is_human(self):
        self.state["files"] = [{"filename": f"f{n}.md", "additions": 0, "deletions": 0} for n in range(3000)]
        self.save()
        self.human("paths: 3000 files or more")

    # size cap

    def test_over_the_line_cap_is_human(self):
        self.change({"big.py": "x\n" * 400})
        self.human("size: 401 changed lines")

    def test_at_the_line_cap_classifies(self):
        self.change({"big.py": "x\n" * 399})
        self.classifies()

    def test_tests_and_lockfiles_are_not_counted(self):
        self.change({"test_big.py": "x\n" * 500, "tests/a.rb": "x\n" * 500, "spec/b_spec.rb": "x\n" * 500,
                     "web/c.test.ts": "x\n" * 500, "go_test.go": "x\n" * 500})
        self.classifies()

    def test_lockfiles_are_not_counted_but_still_human_paths(self):
        self.change({"yarn.lock": "x\n" * 900})
        body = self.human("paths: `yarn.lock`")
        self.assertNotIn("size:", body)

    def test_the_line_cap_comes_from_config(self):
        self.config(autoMaxLines=1)
        self.change({"docs.md": "a\nb\n"})
        self.human("size: 2 changed lines")

    # branch protection

    def test_a_ruleset_requiring_approvals_is_human(self):
        self.state["rules"] = [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]
        self.save()
        self.human("protection: main requires 1 approving review")

    def test_a_ruleset_without_approvals_classifies(self):
        self.state["rules"] = [{"type": "pull_request", "parameters": {"required_approving_review_count": 0}},
                               {"type": "deletion"}]
        self.save()
        self.classifies()

    def test_classic_protection_requiring_approvals_is_human(self):
        self.state["protection"] = {"main": {"required_pull_request_reviews": {"required_approving_review_count": 2}}}
        self.save()
        self.human("protection: main requires 2 approving reviews")

    def test_classic_protection_without_reviews_classifies(self):
        self.state["protection"] = {"main": {"required_status_checks": {"contexts": []}}}
        self.save()
        self.classifies()

    def test_unreadable_classic_protection_is_human(self):
        self.state["protection"] = {"main": "forbidden"}
        self.save()
        self.human("protection: main is protected and its protection is unreadable")

    # together

    def test_every_rule_hit_is_listed(self):
        self.state["pulls"][str(PR)]["user"] = "stranger"
        self.state["rules"] = [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]
        self.save()
        self.config(autoMaxLines=1)
        self.change({"CLAUDE.md": "a\nb\n"})
        self.human("authors:", "paths: `CLAUDE.md`", "size:", "protection:")


class Decide(Cli):
    def setUp(self):
        super().setUp()
        self.all_green()

    def test_an_allowed_kind_is_auto_held_by_shadow_mode(self):
        self.check()
        out = self.decide({"tier": "auto", "kind": "docs", "reason": "Only docs change."})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.splitlines()[0], "auto")
        self.assertIn("shadow mode", out.stdout)
        [c] = self.gate_comments()
        for text in ("tier=auto", "kind=docs", f"head={self.head}", "held=shadow", "Only docs change.",
                     "verify", "review-fix-pr", "qa-pr", "ci", "shadow mode"):
            self.assertIn(text, c["body"])
        self.assertEqual(self.state["pr_labels"][str(PR)], ["merge-gate:auto"])
        self.assertIn("merge-gate:auto", self.state["labels"])
        self.assertEqual(self.state["merged"], [])
        self.assertFalse([x for x in self.state["calls"] if re.search(r"pulls/\d+/merge|graphql", x)])

    def test_an_unknown_kind_is_human(self):
        self.check()
        out = self.decide({"tier": "auto", "kind": "refactor", "reason": "Renames a module."})
        self.assertEqual((out.returncode, out.stdout.splitlines()[0]), (0, "human"), out.stderr)
        [c] = self.gate_comments()
        self.assertIn("tier=human", c["body"])
        self.assertIn("`refactor` is not an auto kind", c["body"])
        self.assertEqual(self.state["pr_labels"][str(PR)], ["merge-gate:human"])

    def test_a_missing_kind_is_human(self):
        self.check()
        out = self.decide({"tier": "auto", "reason": "Looks fine."})
        self.assertEqual(out.stdout.splitlines()[0], "human", out.stderr)
        self.assertIn("named no kind", self.gate_comments()[0]["body"])

    def test_unreadable_classification_is_human(self):
        self.check()
        out = self.decide("auto, docs")
        self.assertEqual(out.stdout.splitlines()[0], "human", out.stderr)
        self.assertIn("unreadable", self.gate_comments()[0]["body"])

    def test_the_classifier_saying_human_is_human(self):
        self.check()
        out = self.decide({"tier": "human", "kind": "docs", "reason": "Docs promise a feature that is missing."})
        self.assertEqual(out.stdout.splitlines()[0], "human", out.stderr)

    def test_auto_kinds_come_from_config(self):
        self.config(autoKinds=["refactor"])
        self.check()
        self.assertEqual(self.decide({"tier": "auto", "kind": "refactor", "reason": "r"}).stdout.splitlines()[0],
                         "auto")
        self.check()
        self.assertEqual(self.decide({"tier": "auto", "kind": "docs", "reason": "r"}).stdout.splitlines()[0],
                         "human")

    def test_head_moved_since_check_refuses(self):
        self.check()
        self.git(self.repo, "checkout", "-q", "agent/docs")
        self.commit("docs.md", "Changed.\n", "Change docs")
        self.git(self.repo, "push", "-q", "origin", "agent/docs")
        out = self.decide({"tier": "auto", "kind": "docs", "reason": "r"})
        self.assertEqual(out.returncode, 2)
        self.assertIn("HEAD moved", out.stderr)
        self.assertEqual((self.gate_comments(), self.state["pr_labels"]), ([], {}))

    def test_decide_without_check_refuses(self):
        out = self.decide({"tier": "auto", "kind": "docs", "reason": "r"})
        self.assertEqual(out.returncode, 2)
        self.assertIn("merge-pr check", out.stderr)

    def test_decide_after_a_human_check_refuses(self):
        shutil.rmtree(self.repo / ".git" / "drive-spec")
        self.check()
        out = self.decide({"tier": "auto", "kind": "docs", "reason": "r"})
        self.assertEqual(out.returncode, 2)
        self.assertIn("human", out.stderr)
        self.assertEqual(self.load()["pr_labels"][str(PR)], ["merge-gate:human"])

    def test_a_rerun_on_an_unchanged_head_updates_one_comment_and_one_label(self):
        self.check()
        self.decide({"tier": "auto", "kind": "docs", "reason": "First pass."})
        self.check()
        out = self.decide({"tier": "auto", "kind": "docs", "reason": "Second pass."})
        self.assertEqual(out.returncode, 0, out.stderr)
        [c] = self.gate_comments()
        self.assertIn("Second pass.", c["body"])
        self.assertNotIn("First pass.", c["body"])
        self.assertEqual(self.state["pr_labels"][str(PR)], ["merge-gate:auto"])

    def test_a_rerun_that_changes_the_tier_swaps_the_label(self):
        self.check()
        self.decide({"tier": "auto", "kind": "docs", "reason": "r"})
        self.check()
        self.decide({"tier": "auto", "kind": "refactor", "reason": "r"})
        self.assertEqual(len(self.gate_comments()), 1)
        self.assertEqual(self.state["pr_labels"][str(PR)], ["merge-gate:human"])


if __name__ == "__main__":
    unittest.main()
