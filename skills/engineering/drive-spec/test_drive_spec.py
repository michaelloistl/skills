"""Tests for the drive-spec script. Run from this directory: PYTHONDONTWRITEBYTECODE=1 python3 -m unittest test_drive_spec"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("drive-spec")
loader = importlib.machinery.SourceFileLoader("drive_spec", str(SCRIPT))
ds = importlib.util.module_from_spec(importlib.util.spec_from_loader("drive_spec", loader))
loader.exec_module(ds)


def issue(n, parent=None, blocked=(), state="open", title=None):
    body = f"## What\n\nSlice {n}.\n"
    if parent is not None:
        body += f"\n## Parent\n\n#{parent}\n"
    if blocked:
        body += "\n## Blocked by\n\n" + "\n".join(f"- #{b}" for b in blocked) + "\n"
    return {"number": n, "title": title or f"Slice {n}", "body": body, "state": state, "pull_request": None}


SPEC = {"number": 10, "title": "Export reports", "body": "## Problem\n\nNo export.\n", "state": "open"}


class Plan(unittest.TestCase):
    def plan(self, issues, heads=(), **kw):
        return ds.build_plan(SPEC, issues, list(heads), **kw)

    def test_orders_slices_by_their_blockers_then_by_number(self):
        p = self.plan([issue(13, 10, [12]), issue(12, 10), issue(11, 10, [13])])
        self.assertEqual([s["number"] for s in p["slices"]], [12, 13, 11])

    def test_native_sub_issues_and_native_blockers_count(self):
        sub = dict(issue(14), parent=10)
        p = self.plan([sub, issue(11, 10)], native_blockers={11: [14]})
        self.assertEqual([s["number"] for s in p["slices"]], [14, 11])

    def test_a_slice_labelled_for_a_person_is_set_aside_and_what_needs_it_waits(self):
        p = self.plan([dict(issue(11, 10), labels=["ready-for-hitl"]), issue(12, 10, [11]), issue(13, 10)])
        self.assertEqual([s["state"] for s in p["slices"]], ["hitl", "waiting", "todo"])
        self.assertEqual(p["slices"][1]["waiting_on"], [11])

    def test_refuses_a_spec_with_no_slices_a_slice_as_spec_and_a_cycle(self):
        self.assertIn("no slices", self.plan([issue(20, 99)])["refuse"])
        self.assertIn("slice, not a spec", ds.build_plan(issue(10, 5), [], [])["refuse"])
        self.assertIn("cycle", self.plan([issue(11, 10, [12]), issue(12, 10, [11])])["refuse"])

    def test_a_slice_waits_on_an_open_blocker_outside_the_spec(self):
        p = self.plan([issue(11, 10, [50]), issue(12, 10, [51])], outside_states={50: "open", 51: "closed"})
        self.assertEqual({s["number"]: s["state"] for s in p["slices"]}, {11: "waiting", 12: "todo"})

    def test_a_closed_slice_is_closed_and_the_spec_branch_is_found(self):
        p = self.plan([issue(11, 10, state="closed")], heads=["agent/local-spec-10-export", "agent/other"])
        self.assertEqual((p["slices"][0]["state"], p["spec_branch"]), ("closed", "agent/local-spec-10-export"))

    def test_blocker_lines(self):
        body = "## Blocked by\n\n- #3, #4\n- [x] acme/app#5\n\nBlocked by: other/repo#6 and #7\n"
        self.assertEqual(ds.blockers_of(body, "acme/app"), [3, 4, 5, 7])


class Fill(unittest.TestCase):
    def test_fills_keeps_or_drops_conditionals_and_refuses_a_missing_placeholder(self):
        f = Path(tempfile.mkdtemp()) / "B.md"
        f.write_text('x\n```markdown\nAt <path>. Spec: <spec pointer: a hint>.<If PR: " PR #<n>.">\n```\n')
        self.assertEqual(ds.fill(f, {"path": "/w", "spec pointer": "#10"}), "At /w. Spec: #10.")
        self.assertEqual(ds.fill(f, {"path": "/w", "spec pointer": "#10", "n": 3}, keep=("PR",)),
                         "At /w. Spec: #10. PR #3.")
        with self.assertRaises(ds.Failed):
            ds.fill(f, {"nope": 1})

    def test_every_brief_fills(self):
        ds.fill(ds.HERE / "IMPLEMENTER.md", {"path": "/w", "repo": "a/b", "m": 11, "spec": 10, "start": "abc"})
        fixer = ds.fill(ds.HERE / "FIXER.md", {"path": "/w", "findings": "/f.json", "spec": 10, "which": "Fix it"})
        self.assertNotIn("<", fixer.replace("<findings>", ""))
        out = ds.fill(ds.HERE.parent / "review-fix-pr" / "REVIEWER.md",
                      {"path": "/w", "base": "origin/main", "head": "h", "out": "/o", "spec pointer": "#10"})
        self.assertNotIn("<If", out)


def result_log(path, text, **extra):
    events = [{"type": "system", "subtype": "init", "session_id": "s-1"}, dict({"type": "result", "result": text},
                                                                               **extra)]
    Path(path).write_text("".join(json.dumps(e) + "\n" for e in events))


class Report(unittest.TestCase):
    def setUp(self):
        self.log = Path(tempfile.mkdtemp()) / "agent.log"

    def test_parses_the_report_ending_the_last_response(self):
        result_log(self.log, 'Done.\n<report>{"done": true, "sha": "abc1234", "summary": "s", "deviations": [], '
                             '"unverified": ["x"]}</report>')
        self.assertEqual(ds.parse_report(self.log)["unverified"], ["x"])

    def test_refuses_a_missing_or_malformed_report(self):
        for text in ("no block", "<report>{nope}</report>", '<report>{"done": "yes"}</report>'):
            result_log(self.log, text)
            with self.assertRaises(ds.BadReport):
                ds.parse_report(self.log)

    def test_a_usage_limit_names_its_reset(self):
        resets = (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()
        events = [{"type": "system", "subtype": "init", "session_id": "s"},
                  {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": resets}},
                  {"type": "result", "is_error": True, "result": "You've hit your usage limit"}]
        self.log.write_text("".join(json.dumps(e) + "\n" for e in events))
        limit = ds.usage_limit(self.log)
        self.assertAlmostEqual(limit["until"].timestamp(), resets, delta=1)
        result_log(self.log, "fine")
        self.assertIsNone(ds.usage_limit(self.log))


class NetworkRetry(unittest.TestCase):
    def setUp(self):
        self.calls, self.sleeps, self.answers = [], [], []
        real_run, real_sleep = ds.subprocess.run, ds.time.sleep

        def run(cmd, **kw):
            self.calls.append(cmd)
            code, out, err = self.answers.pop(0)
            return subprocess.CompletedProcess(cmd, code, out, err)

        ds.subprocess.run, ds.time.sleep = run, self.sleeps.append
        self.addCleanup(setattr, ds.subprocess, "run", real_run)
        self.addCleanup(setattr, ds.time, "sleep", real_sleep)

    def test_a_read_retries_a_reset_but_a_write_does_not(self):
        self.answers = [(1, "", "connection reset by peer"), (0, "{}", "")]
        self.assertEqual(ds.gh("repos/a/b/issues/1"), "{}")
        self.answers = [(1, "", "connection reset by peer")]
        with self.assertRaises(ds.Failed):
            ds.gh("repos/a/b/issues/1/comments", "-f", "body=x")
        self.assertEqual(len(self.calls), 3)


class WaitForMemory(unittest.TestCase):
    def wait(self, *shortages):
        answers = [("", s) for s in shortages]
        run = mock.Mock()
        with mock.patch.object(ds, "read_memory", side_effect=answers), \
                mock.patch.object(ds.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            return ds.wait_for_memory(run, 11), sleep.call_count, run.status.call_args_list

    def test_goes_on_at_once_with_room(self):
        self.assertEqual(self.wait(None), (None, 0, []))

    def test_waits_until_memory_is_back_and_says_so_in_the_status(self):
        short = "memory pressure warning"
        result, sleeps, statuses = self.wait(short, short, None)
        self.assertEqual((result, sleeps), (None, 2))
        wait = statuses[0].kwargs["memory_wait"]
        self.assertRegex(wait, rf"^#11 not started: {short}; halts at \d\d:\d\d if memory stays short$")
        self.assertEqual(statuses[0].kwargs["summary"], f"WAITING FOR MEMORY: {wait}")
        self.assertIsNone(statuses[-1].kwargs["memory_wait"])


class Guarded(unittest.TestCase):
    def test_names_a_deleted_test_and_a_changed_gate_file(self):
        tmp = Path(tempfile.mkdtemp())
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t")
        run = lambda *a: subprocess.run(["git", "-C", str(tmp), *a], check=True, capture_output=True, env=env)
        run("init", "-q")
        (tmp / "test").mkdir()
        (tmp / "test" / "a_test.rb").write_text("x")
        (tmp / "bin").mkdir()
        (tmp / "bin" / "gate").write_text("x")
        run("add", ".")
        run("commit", "-qm", "a")
        start = subprocess.run(["git", "-C", str(tmp), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        (tmp / "test" / "a_test.rb").unlink()
        (tmp / "bin" / "gate").write_text("y")
        run("commit", "-qam", "b")
        self.assertEqual(ds.guarded_changes(tmp, "bin/gate && echo", start),
                         ["bin/gate (a gate file, changed)", "test/a_test.rb (a test, deleted)"])


FAKE_GH = r"""
import json, os, re, subprocess, sys, urllib.parse
from datetime import datetime, timezone

STATE = os.path.join(os.environ["FIX"], "gh.json")
st = json.load(open(STATE))
args = sys.argv[1:]
st["calls"].append(" ".join(args))
assert args[0] == "api", args
method, endpoint, fields, jq, silent, i = None, None, {}, None, False, 1
include, if_none_match = False, None
while i < len(args):
    a = args[i]
    if a == "--paginate": pass
    elif a == "-i": include = True
    elif a == "-H":
        i += 1; name, _, value = args[i].partition(":")
        if name.lower() == "if-none-match": if_none_match = value.strip()
    elif a == "--silent": silent = True
    elif a == "--jq": i += 1; jq = args[i]
    elif a == "-X": i += 1; method = args[i]
    elif a in ("-f", "-F"):
        i += 1; k, v = args[i].split("=", 1)
        fields[k] = (v == "true") if a == "-F" and v in ("true", "false") else v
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


def pull(p):
    return {"number": p["number"], "state": p["state"], "draft": p["draft"], "title": p["title"],
            "body": p["body"], "merged_at": p["merged_at"], "mergeable": p.get("mergeable", True),
            "html_url": f"https://github.com/acme/app/pull/{p['number']}",
            "base": {"ref": p["base"]}, "head": {"ref": p["head"], "sha": p.get("merged_sha") or sha(p["head"])}}


def issue(n):
    i = st["issues"].get(str(n)) or die(f"HTTP 404 issue {n}")
    return dict(i, labels=[{"name": l} for l in i["labels"]])


def touch(n):
    st["issues"][str(n)]["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


out = None
if "/".join(parts) in st.get("fail_once", []):
    st["fail_once"].remove("/".join(parts))
    die(f"HTTP 502 Bad Gateway ({path})")
if path == "search/issues":
    lagging = st.get("list_lag", {})
    term = re.match(r'"(#\d+)"', q["q"]).group(1)
    copies = [dict(lagging[n], labels=[{"name": l} for l in lagging[n]["labels"]]) if n in lagging else issue(n)
              for n in st["issues"] if n not in st.get("search_lag", [])]
    out = {"items": [i for i in copies if term in (i.get("body") or "") and not i.get("pull_request")]}
elif method == "GET" and parts == []:
    out = {"default_branch": "main"}
elif parts == ["issues"] and method == "GET":
    lagging = st.get("list_lag", {})
    out = [dict(lagging[n], labels=[{"name": l} for l in lagging[n]["labels"]]) if n in lagging else issue(n)
           for n in st["issues"]
           if n in lagging or "since" not in q or st["issues"][n].get("updated_at", "2000-01-01T00:00:00Z") >= q["since"]]
elif len(parts) == 2 and parts[0] == "issues" and method == "GET":
    out = issue(parts[1])
elif len(parts) == 2 and parts[0] == "issues" and method == "PATCH":
    st["issues"][parts[1]].update(state=fields["state"])
    touch(parts[1])
    out = issue(parts[1])
elif parts[:1] == ["issues"] and parts[2:] == ["dependencies", "blocked_by"]:
    out = [issue(b) for b in st.get("deps", {}).get(parts[1], [])]
elif parts[:1] == ["issues"] and parts[2:] == ["sub_issues"]:
    out = [dict(issue(n), parent_issue_url=f"https://api.github.com/repos/acme/app/issues/{parts[1]}")
           for n in st.get("sub_issues", [])]
elif parts[:1] == ["issues"] and parts[2:] == ["comments"] and method == "GET":
    out = [c for c in st["comments"] if c["issue"] == int(parts[1])]
elif parts[:1] == ["issues"] and parts[2:] == ["comments"] and method == "POST":
    st["comments"].append({"id": 900 + len(st["comments"]), "issue": int(parts[1]), "body": fields["body"]})
elif parts[:2] == ["issues", "comments"] and method == "PATCH":
    next(c for c in st["comments"] if c["id"] == int(parts[2]))["body"] = fields["body"]
elif parts[:1] == ["labels"] and len(parts) == 2:
    name = urllib.parse.unquote(parts[1])
    if name not in st.setdefault("labels", []):
        die("HTTP 404 label")
    out = {"name": name}
elif parts == ["labels"] and method == "POST":
    st.setdefault("labels", []).append(fields["name"])
elif parts[:1] == ["issues"] and parts[2:] == ["labels"] and method == "POST":
    if fields["labels[]"] not in st.get("labels", []):
        die("HTTP 422 label missing")
    st["issues"][parts[1]]["labels"].append(fields["labels[]"])
    touch(parts[1])
elif parts[:1] == ["issues"] and parts[2:3] == ["labels"] and method == "DELETE":
    labels = st["issues"][parts[1]]["labels"]
    name = urllib.parse.unquote(parts[3])
    if name not in labels:
        die("HTTP 404 label")
    labels.remove(name)
    touch(parts[1])
elif parts == ["pulls"] and method == "GET":
    head = q.get("head", "").split(":")[-1]
    out = [pull(p) for p in st["pulls"] if (q.get("state") in (None, "all") or p["state"] == q["state"])
           and p["base"] == q.get("base", p["base"]) and (not head or p["head"] == head)]
elif parts == ["pulls"] and method == "POST":
    if not sha(fields["head"]):
        die("HTTP 422 head not on origin")
    p = {"number": 100 + len(st["pulls"]), "state": "open", "draft": fields.get("draft", False),
         "title": fields["title"], "body": fields["body"], "base": fields["base"], "head": fields["head"],
         "merged_at": None}
    st["pulls"].append(p)
    out = pull(p)
elif parts[:1] == ["pulls"] and parts[2:] == ["comments"] and method == "GET":
    out = st.get("review_comments", {}).get(parts[1], [])
elif parts[:1] == ["pulls"] and len(parts) == 2 and method == "PATCH":
    next(p for p in st["pulls"] if p["number"] == int(parts[1]))["body"] = fields["body"]
elif parts[:1] == ["pulls"] and len(parts) == 2:
    out = pull(next(p for p in st["pulls"] if p["number"] == int(parts[1])))
elif parts[:1] == ["pulls"] and parts[2:] == ["merge"] and method == "PUT":
    p = next(p for p in st["pulls"] if p["number"] == int(parts[1]))
    if fields.get("sha") != sha(p["head"]):
        die("HTTP 409 head moved")
    import tempfile
    work = tempfile.mkdtemp(dir=os.environ["FIX"])
    for cmd in (["clone", "-q", origin, work], ["-C", work, "checkout", "-q", p["base"]],
                ["-C", work, "merge", "-q", "--no-ff", "-m", f"Merge pull request #{p['number']} from acme/{p['head']}",
                 f"origin/{p['head']}"], ["-C", work, "push", "-q", "origin", p["base"]]):
        subprocess.run(["git", *cmd], check=True, capture_output=True)
    p.update(state="closed", merged_at=datetime.now(timezone.utc).isoformat(), merged_sha=sha(p["head"]))
else:
    die(f"unexpected gh {' '.join(args)}")

if include:
    import hashlib
    etag = 'W/"' + hashlib.sha1(json.dumps(out, sort_keys=True).encode()).hexdigest() + '"'
    if if_none_match and if_none_match.removeprefix("W/") == etag.removeprefix("W/"):
        st.setdefault("not_modified", []).append(endpoint)
        json.dump(st, open(STATE, "w"))
        print(f"HTTP/2.0 304 Not Modified\nEtag: {etag.removeprefix('W/')}\n")
        if jq:
            print("unexpected end of JSON input", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    print(f"HTTP/2.0 200 OK\nEtag: {etag}\n")
json.dump(st, open(STATE, "w"))
if out is not None and not silent:
    if jq:
        sys.stdout.write(subprocess.run(["jq", "-rc", jq], input=json.dumps(out), capture_output=True,
                                        text=True, check=True).stdout)
    else:
        print(json.dumps(out))
"""
FAKE_AGENT = r"""
import json, os, re, subprocess, sys
fix = os.environ["FIX"]
args = sys.argv[1:]
prompt = args[-1]
session = args[args.index("--resume") + 1] if "--resume" in args else None
m = session.split("-")[1] if session else re.search(r"brief-(\d+)\.md", prompt).group(1)
with open(os.path.join(fix, f"spawns-{m}"), "a") as f:
    f.write(("resume" if session else "start") + "\n")
mode_file = os.path.join(fix, f"mode-{m}")
mode = open(mode_file).read().strip() if os.path.exists(mode_file) else "ok"
runs = len(open(os.path.join(fix, f"spawns-{m}")).read().split())

def git(*a):
    return subprocess.run(["git", *a], check=True, capture_output=True, text=True).stdout.strip()

def commit(name, text="x\n"):
    open(name, "w").write(text)
    git("add", name)
    git("commit", "-qm", f"Add {name}")

def report(done=True, summary="Built it.", deviations=()):
    return "<report>" + json.dumps({"done": done, "sha": git("rev-parse", "HEAD"), "summary": summary,
                                    "deviations": list(deviations), "unverified": []}) + "</report>"

print(json.dumps({"type": "system", "subtype": "init", "session_id": f"s-{m}"}), flush=True)
text = None
if mode == "ok" and not session:
    commit(f"slice-{m}.txt")
elif mode == "red-once":
    if not session:
        commit("RED")
    else:
        git("rm", "-q", "RED"); git("commit", "-qm", "Remove RED")
elif mode == "always-red":
    commit(f"RED", f"{runs}\n")
    text = report()
elif mode == "stuck":
    text = report(done=False, summary="the export needs a decision")
elif mode == "no-commit":
    text = report()
elif mode == "noreport":
    if not session:
        commit(f"slice-{m}.txt")
        text = "I am done but forgot the block."
    else:
        text = report()
elif mode == "never-reports":
    if not session:
        commit(f"slice-{m}.txt")
    text = "Still no block."
elif mode == "dirty":
    if not session:
        commit(f"slice-{m}.txt")
        open("stray.txt", "w").write("x")
    else:
        os.remove("stray.txt")
    text = report()
elif mode == "red-no-fix":
    if not session:
        commit("RED")
elif mode == "fix":
    if os.path.exists("RED"):
        git("rm", "-q", "RED"); git("commit", "-qm", "Remove RED")
    commit(f"slice-{m}.txt")
elif mode == "peek":
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    open(os.path.join(fix, "peek.json"), "w").write(open(os.path.join(common, "drive-spec", "status", "spec-10.json")).read())
    commit(f"slice-{m}.txt")
elif mode == "touches-gate-silent":
    if not session:
        commit("gate.sh", "true && true\n")
    text = report()
elif mode == "touches-gate":
    if not session:
        commit("gate.sh", "true && true\n")
        text = report()
    else:
        text = report(deviations=["gate.sh: the slice needs a second gate step"])
text = text or "Done.\n" + report()
print(json.dumps({"type": "result", "result": text}), flush=True)
"""

GATE = 'echo run >> "$COUNTER"; test ! -f RED'


FAKE_SYSCTL = r'''
import os, sys
calm = {"kern.memorystatus_vm_pressure_level": "1", "vm.swapusage": "total = 0.00M  used = 0.00M  free = 0.00M",
        "hw.memsize": "34359738368"}
name = sys.argv[-1]
if name in calm:
    print(calm[name])
else:
    os.execv("/usr/sbin/sysctl", ["sysctl", *sys.argv[1:]])
'''


class Cli(unittest.TestCase):
    """The script end to end: real git against a bare origin, a fake `gh` holding the tracker, a fake agent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="drive-spec-test-")).resolve()
        self.origin, self.repo, self.counter = self.tmp / "origin.git", self.tmp / "repo", self.tmp / "gate-runs"
        (self.tmp / "bin").mkdir()
        for name, src in (("gh", FAKE_GH), ("claude", FAKE_AGENT), ("sysctl", FAKE_SYSCTL)):
            f = self.tmp / "bin" / name
            f.write_text(f"#!{sys.executable}\n{src}")
            f.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "REX_", "CLAUDE_CODE_"))}
        self.env.update(PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}", FIX=str(self.tmp),
                        COUNTER=str(self.counter), DRIVE_SPEC_MAX_MEMORY="101", DRIVE_SPEC_POLL_SECONDS="0", GIT_AUTHOR_NAME="t",
                        GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(self.tmp, "clone", "-q", str(self.origin), str(self.repo))
        (self.repo / "README").write_text("hello\n")
        self.git(self.repo, "add", "README")
        self.git(self.repo, "commit", "-qm", "Start")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.config({"verify": GATE})
        with open(self.repo / ".git" / "info" / "exclude", "a") as f:
            f.write(".claude/\n")
        self.state = {"origin": str(self.origin), "calls": [], "pulls": [], "comments": [], "issues": {
            "10": self.issue(10, "Export reports", "## Problem\n\nNo export.\n"),
            "11": self.issue(11, "Create the serializer", "## Parent\n\n#10\n"),
            "12": self.issue(12, "Wire the route", "## Parent\n\n#10\n\n## Blocked by\n\n#11\n")}}
        self.save()
        self.wt = self.repo / ".claude" / "worktrees" / "spec-10"
        self.notes = self.repo / ".git" / "drive-spec" / "spec-10"

    def config(self, cfg, slice_gate=True):
        """`slice_gate` sets `sliceVerify` to the verify gate, so a red slice goes back to its agent."""
        if slice_gate and "sliceVerify" not in cfg:
            cfg = dict(cfg, sliceVerify=cfg["verify"])
        (self.repo / ".claude").mkdir(exist_ok=True)
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(cfg))

    def issue(self, n, title, body, labels=()):
        return {"number": n, "title": title, "body": body, "state": "open", "pull_request": None,
                "labels": list(labels)}

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                              env=getattr(self, "env", None)).stdout.strip()

    def save(self):
        (self.tmp / "gh.json").write_text(json.dumps(self.state))

    def load(self):
        self.state = json.loads((self.tmp / "gh.json").read_text())
        return self.state

    def ds(self, *args):
        return subprocess.run([str(SCRIPT), *map(str, args)], cwd=self.repo, env=self.env, capture_output=True,
                              text=True, timeout=120)

    def mode(self, m, mode):
        (self.tmp / f"mode-{m}").write_text(mode)

    def spawns(self, m):
        f = self.tmp / f"spawns-{m}"
        return f.read_text().split() if f.exists() else []

    def gate_runs(self):
        return len(self.counter.read_text().split()) if self.counter.exists() else 0

    def comments(self, n):
        return [c["body"] for c in self.load()["comments"] if c["issue"] == n]

    def status(self):
        return json.loads((self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").read_text())


class Build(Cli):
    def test_builds_both_slices_in_order_onto_the_spec_branch(self):
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        st = self.load()
        self.assertEqual((st["issues"]["11"]["state"], st["issues"]["12"]["state"]), ("closed", "closed"))
        log = self.git(self.repo, "log", "--format=%s", "origin/agent/local-spec-10-export-reports")
        self.assertEqual(log.splitlines()[:2], ["Add slice-12.txt", "Add slice-11.txt"])
        self.assertEqual(len(st["pulls"]), 1)
        self.assertEqual((st["pulls"][0]["draft"], st["pulls"][0]["body"]), (True, "Refs #10"))
        self.assertIn("Add slice-11.txt", self.comments(11)[0])
        self.assertEqual(self.gate_runs(), 2)
        self.assertEqual(self.status()["next"], "drive-spec review 10")
        self.assertNotIn("agent:in-progress", st["issues"]["11"]["labels"])
        self.assertIn("next: drive-spec review 10", r.stdout)

    def test_a_red_gate_goes_back_to_the_same_agent(self):
        self.mode(11, "red-once")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.spawns(11), ["start", "resume"])
        self.assertEqual(self.gate_runs(), 3)

    def test_halts_before_a_slice_when_memory_stays_short(self):
        self.env.update(DRIVE_SPEC_MAX_MEMORY="-1", DRIVE_SPEC_MAX_SWAP_GB="-1", DRIVE_SPEC_MEMORY_WAIT_MINUTES="0")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.spawns(11), [])
        self.assertIn("no memory to build #11", self.comments(10)[-1])
        self.assertNotIn("agent:blocked", self.load()["issues"]["11"]["labels"])
        self.env.update(DRIVE_SPEC_MAX_MEMORY="101", DRIVE_SPEC_MAX_SWAP_GB="99")
        self.assertEqual(self.ds("build", 10).returncode, 0)

    def test_halts_after_max_reds(self):
        self.config({"verify": GATE, "maxReds": 2})
        self.mode(11, "always-red")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.gate_runs(), 2)
        self.assertIn("agent:blocked", self.load()["issues"]["11"]["labels"])
        self.assertIn("drive-spec halted on #11", self.comments(10)[-1])
        self.assertEqual(self.status()["state"], "halted")

    def test_an_agent_that_stops_halts_the_run(self):
        self.mode(11, "stuck")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3)
        self.assertIn("the export needs a decision", self.comments(10)[-1])
        self.assertEqual(self.gate_runs(), 0)

    def test_a_slice_stuck_with_nothing_built_leaves_the_independent_ones_to_build(self):
        self.state["issues"]["13"] = self.issue(13, "Add the docs", "## Parent\n\n#10\n")
        self.save()
        self.mode(11, "stuck")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        states = {n: i["state"] for n, i in self.load()["issues"].items()}
        self.assertEqual((states["11"], states["12"], states["13"]), ("open", "open", "closed"))
        self.assertEqual(self.spawns(11), ["start"])
        self.assertIn("#11: its agent stopped: the export needs a decision", self.comments(10)[-1])
        self.assertIn("agent:blocked", self.state["issues"]["11"]["labels"])
        self.assertEqual(self.ds("next", 10).stdout.strip(), "drive-spec build 10")

    def test_a_halted_slice_given_a_blocker_waits_for_it_and_keeps_its_own_commits(self):
        self.config({"verify": GATE + " && sh gate.sh"})
        (self.repo / "gate.sh").write_text("true\n")
        self.git(self.repo, "add", "gate.sh")
        self.git(self.repo, "commit", "-qm", "Add gate.sh")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.mode(11, "never-reports")
        self.assertEqual(self.ds("build", 10).returncode, 3)
        self.load()["issues"]["13"] = self.issue(13, "Add the model", "## Parent\n\n#10\n")
        self.state["issues"]["11"]["body"] += "\n## Blocked by\n\n#13\n"
        self.save()
        self.mode(13, "touches-gate")
        self.mode(11, "no-commit")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        landed = json.loads((self.notes / "landed.json").read_text())
        self.assertEqual([(x["number"], [c.split(" ", 1)[1] for c in x["commits"]]) for x in landed],
                         [(13, ["Add gate.sh"]), (11, ["Add slice-11.txt"]), (12, ["Add slice-12.txt"])])
        self.assertEqual(self.spawns(11), ["start", "resume", "start"])

    def test_a_halt_names_the_slices_set_aside_before_it(self):
        self.state["issues"]["13"] = self.issue(13, "Add the docs", "## Parent\n\n#10\n")
        self.save()
        self.mode(11, "stuck")
        self.mode(13, "never-reports")
        self.assertEqual(self.ds("build", 10).returncode, 3)
        for text in (self.comments(10)[-1], self.status()["summary"]):
            self.assertIn("halted on #13: its agent gave no valid report", text)
            self.assertIn("#11: its agent stopped: the export needs a decision", text)

    def test_slice_verify_judges_slices_and_the_gate_judges_the_review(self):
        self.config({"verify": GATE, "sliceVerify": "sh slice.sh", "qa": False})
        (self.repo / "slice.sh").write_text('echo slice >> "$COUNTER"\n')
        self.git(self.repo, "add", "slice.sh")
        self.git(self.repo, "commit", "-qm", "Add the slice gate")
        self.git(self.repo, "push", "-q", "origin", "main")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.counter.read_text().split(), ["slice", "slice"])
        self.assertIn("reviewer subagent", self.ds("review", 10).stdout)
        self.assertEqual(self.counter.read_text().split(), ["slice", "slice", "run"])

    def test_with_no_slice_gate_slices_land_on_their_agents_checks_and_the_review_runs_the_gate_once(self):
        self.config({"verify": GATE, "qa": False}, slice_gate=False)
        self.mode(11, "red-once")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.gate_runs(), 0)
        self.assertEqual(self.spawns(11), ["start"])
        self.assertIn("checked by its agent at", self.comments(11)[0])
        r = self.ds("review", 10)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("next: a fresh fixer subagent", r.stdout)
        self.assertEqual(self.gate_runs(), 1)

    def test_a_slice_for_a_person_does_not_hold_the_run(self):
        self.state["issues"]["12"]["labels"] = ["ready-for-hitl"]
        self.save()
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.spawns(12), [])
        self.assertIn("done: all 1 slices landed, by hand: #12", r.stdout)
        self.assertIn("reviewer subagent", self.ds("review", 10).stdout)

    def test_a_spec_with_only_slices_for_a_person_halts(self):
        for m in ("11", "12"):
            self.state["issues"][m]["labels"] = ["ready-for-hitl"]
        self.save()
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("nothing to build: #11, #12 left to a person", self.comments(10)[-1])

    def test_a_missing_report_is_asked_for_once(self):
        self.mode(11, "noreport")
        self.assertEqual(self.ds("build", 10).returncode, 0)
        self.assertEqual(self.spawns(11), ["start", "resume"])

    def test_a_report_missing_twice_halts(self):
        self.mode(11, "never-reports")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3)
        self.assertIn("no valid report", self.comments(10)[-1])

    def test_a_dirty_worktree_goes_back_to_the_agent(self):
        self.mode(11, "dirty")
        self.assertEqual(self.ds("build", 10).returncode, 0)
        self.assertEqual(self.spawns(11), ["start", "resume"])

    def test_a_changed_gate_file_must_be_named_as_a_deviation(self):
        self.config({"verify": GATE + " && sh gate.sh"})
        self.mode(11, "touches-gate")
        (self.repo / "gate.sh").write_text("true\n")
        self.git(self.repo, "add", "gate.sh")
        self.git(self.repo, "commit", "-qm", "Add gate.sh")
        self.git(self.repo, "push", "-q", "origin", "main")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.spawns(11), ["start", "resume"])
        landed = json.loads((self.notes / "landed.json").read_text())
        self.assertEqual(landed[0]["deviations"], ["gate.sh: the slice needs a second gate step"])

    def test_a_red_answered_with_no_new_commit_halts(self):
        self.mode(11, "red-no-fix")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.spawns(11), ["start", "resume"])
        self.assertIn("no new commit", self.comments(10)[-1])

    def test_a_run_resumed_after_max_reds_verifies_again_and_lands_unblocked(self):
        self.config({"verify": GATE, "maxReds": 2})
        self.mode(11, "always-red")
        self.assertEqual(self.ds("build", 10).returncode, 3)
        self.mode(11, "fix")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        st = self.load()
        self.assertEqual(st["issues"]["11"]["state"], "closed")
        self.assertNotIn("agent:blocked", st["issues"]["11"]["labels"])

    def test_a_resumed_halt_still_judges_the_commits_made_before_it(self):
        self.config({"verify": GATE + " && sh gate.sh"})
        (self.repo / "gate.sh").write_text("true\n")
        self.git(self.repo, "add", "gate.sh")
        self.git(self.repo, "commit", "-qm", "Add gate.sh")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.mode(11, "touches-gate-silent")
        self.assertEqual(self.ds("build", 10).returncode, 3)
        self.mode(11, "ok")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("gate.sh (a gate file, changed)", self.comments(10)[-1])
        self.assertEqual(self.load()["issues"]["11"]["state"], "open")

    def test_the_agents_map_names_the_running_agent_until_it_lands(self):
        self.mode(11, "peek")
        self.assertEqual(self.ds("build", 10).returncode, 0)
        agent = json.loads((self.tmp / "peek.json").read_text())["agents"]["11"]
        self.assertEqual((agent["role"], agent["log"]), ("implementer", str(self.notes / "logs" / "agent-11.log")))
        self.assertNotIn("agents", self.status())

    def test_resumes_a_halted_run_where_it_stopped(self):
        self.mode(11, "stuck")
        self.assertEqual(self.ds("build", 10).returncode, 3)
        self.mode(11, "ok")
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.load()["issues"]["12"]["state"], "closed")


class PlanCli(Cli):
    def test_next_plans_a_spec_with_no_run_yet(self):
        r = self.ds("next", 10)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "drive-spec plan 10"))

    def test_max_age_reuses_a_plan_read_within_it(self):
        first = self.ds("plan", 10, "--json", "--max-age", 60)
        self.assertEqual(first.returncode, 0, first.stderr)
        calls = len(self.load()["calls"])
        second = self.ds("plan", 10, "--json", "--max-age", 60)
        self.assertEqual((second.returncode, second.stdout), (0, first.stdout))
        self.assertEqual(len(self.load()["calls"]), calls)


class Verify(Cli):
    def test_records_one_verdict_per_commit_and_never_reruns_it(self):
        args = ("verify", "pr-7", self.repo, "--gate", GATE)
        self.assertEqual(self.ds(*args).returncode, 0)
        r = self.ds(*args)
        self.assertEqual(r.returncode, 0)
        self.assertIn("(already verified)", r.stdout)
        self.assertEqual(self.gate_runs(), 1)

    def test_refuses_while_another_command_runs_on_the_spec(self):
        import fcntl
        lock = self.repo / ".git" / "drive-spec" / "spec-10" / "lock"
        lock.parent.mkdir(parents=True)
        with open(lock, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            r = self.ds("verify", 10)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("runs on spec-10", r.stderr)
        self.assertEqual(self.gate_runs(), 0)

    def test_refuses_uncommitted_changes(self):
        (self.repo / "README").write_text("changed\n")
        self.assertEqual(self.ds("verify", "pr-7", self.repo, "--gate", GATE).returncode, 2)

    def test_a_named_worktrees_gate_stops_at_the_minutes_its_own_config_sets(self):
        wt = self.tmp / "pr-7"
        self.git(self.repo, "worktree", "add", "-q", "--detach", wt)
        (wt / ".claude").mkdir()
        (wt / ".claude" / "drive-spec.json").write_text(json.dumps({"verifyTimeoutMinutes": 0.005}))
        r = self.ds("verify", "pr-7", wt, "--gate", "sleep 5")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("the gate ran past 0.005 minutes", r.stdout)


class Review(Cli):
    def setUp(self):
        super().setUp()
        self.config({"verify": GATE, "qa": False})
        r = self.ds("build", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def findings(self, *found):
        head = self.git(self.wt, "rev-parse", "HEAD")
        out = self.notes / "review" / f"findings-{head[:12]}.json"
        out.write_text(json.dumps({"head": head, "findings": list(found)}))

    def brief(self):
        head = self.git(self.wt, "rev-parse", "HEAD")
        return (self.notes / "review" / f"brief-{head[:12]}.md").read_text()

    def test_one_pass_fixes_bug_and_rule_findings_and_leaves_judgement_to_the_operator(self):
        r = self.ds("review", 10)
        self.assertIn("reviewer subagent on model `opus`", r.stdout)
        self.findings({"kind": "bug", "path": "slice-11.txt", "line": 1, "finding": "Wrong.", "fails": "x"},
                      {"kind": "judgement", "path": "slice-12.txt", "line": 1, "finding": "Rename.",
                       "recommend": "Call it y."})
        r = self.ds("review", 10)
        self.assertIn("fixer subagent on model `sonnet`", r.stdout)
        (self.wt / "slice-11.txt").write_text("fixed\n")
        self.git(self.wt, "commit", "-qam", "Fix the slice")
        r = self.ds("review", 10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("review done: 1 finding(s) fixed, 1 judgement call(s) left", r.stdout)
        r = self.ds("finish", 10, "done")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        body = self.load()["pulls"][0]["body"]
        self.assertTrue(body.startswith("Refs #10"))
        self.assertIn("## Left from review\n\n- slice-12.txt:1 Rename. Recommend: Call it y.", body)
        self.assertTrue(self.wt.exists())
        self.assertEqual(self.status()["state"], "done")

    def test_a_red_before_the_review_goes_to_a_fixer_then_the_reviewer(self):
        (self.wt / "RED").write_text("x\n")
        self.git(self.wt, "add", "RED")
        self.git(self.wt, "commit", "-qm", "Break the gate")
        r = self.ds("review", 10)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("next: a fresh fixer subagent", r.stdout)
        self.assertEqual((self.status()["step"], self.status()["state"]), ("review", "running"))
        red = json.loads(next((self.notes / "review").glob("red-*.json")).read_text())
        self.assertIn(".log", red["findings"][0]["fails"])
        self.git(self.wt, "rm", "-q", "RED")
        self.git(self.wt, "commit", "-qm", "Mend the gate")
        self.assertIn("reviewer subagent", self.ds("review", 10).stdout)
        self.findings()
        self.ds("review", 10)
        r = self.ds("finish", 10, "done")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def findings_file(self):
        return next((self.notes / "review").glob("findings-*.json"))

    def test_findings_go_to_fresh_fixers_in_batches_by_file_with_one_gate_after_the_last(self):
        self.ds("review", 10)
        bug = {"kind": "bug", "line": 1, "fails": "x"}
        self.findings(*[dict(bug, path="slice-11.txt", finding=f"A{i}.") for i in range(3)],
                      *[dict(bug, path="slice-12.txt", finding=f"B{i}.") for i in range(3)],
                      dict(bug, path="README", finding="C."))
        r = self.ds("review", 10)
        self.assertIn("next: a fresh fixer subagent", r.stdout)
        batches = [x.get("batch") for x in json.loads(self.findings_file().read_text())["findings"]]
        self.assertEqual(batches, [1, 1, 1, None, None, None, None])
        brief = next((self.notes / "review").glob("fix-*-1.md")).read_text()
        self.assertIn('Fix each finding marked `"batch": 1`', brief)
        self.assertIn("fixing batch 1: 3 finding(s), 4 after it", self.status()["summary"])
        self.assertIn("fixer subagent", self.ds("review", 10).stdout)
        self.assertFalse(list((self.notes / "review").glob("fix-*-2.md")))
        runs = self.gate_runs()
        (self.wt / "slice-11.txt").write_text("fixed\n")
        self.git(self.wt, "commit", "-qam", "Fix A")
        r = self.ds("review", 10)
        self.assertIn("fix-", r.stdout)
        batches = [x.get("batch") for x in json.loads(self.findings_file().read_text())["findings"]]
        self.assertEqual(batches, [1, 1, 1, 2, 2, 2, 2])
        self.assertEqual(self.gate_runs(), runs)
        (self.wt / "slice-12.txt").write_text("fixed\n")
        self.git(self.wt, "commit", "-qam", "Fix B and C")
        r = self.ds("review", 10)
        self.assertIn("review done: 7 finding(s) fixed", r.stdout)
        self.assertEqual(self.gate_runs(), runs + 1)

    def test_a_red_after_the_fixes_goes_to_a_fresh_fixer(self):
        self.ds("review", 10)
        self.findings({"kind": "bug", "path": "slice-11.txt", "line": 1, "finding": "Wrong.", "fails": "x"})
        self.ds("review", 10)
        (self.wt / "RED").write_text("x\n")
        self.git(self.wt, "add", "RED")
        self.git(self.wt, "commit", "-qm", "Fix it badly")
        r = self.ds("review", 10)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("fix-red-", r.stdout)
        self.assertIn("red after the review fixes", next((self.notes / "review").glob("red-*.json")).read_text())
        self.git(self.wt, "rm", "-q", "RED")
        self.git(self.wt, "commit", "-qm", "Mend it")
        self.assertIn("review done: 1 finding(s) fixed", self.ds("review", 10).stdout)

    def test_a_judgement_the_operator_accepts_is_fixed_and_gated_and_the_fix_alone_reviewed(self):
        self.ds("review", 10)
        self.findings({"kind": "bug", "path": "slice-11.txt", "line": 1, "finding": "Wrong.", "fails": "x"},
                      {"kind": "judgement", "path": "slice-12.txt", "line": 1, "finding": "Rename.", "recommend": "y"},
                      {"kind": "judgement", "path": "slice-12.txt", "line": 1, "finding": "Split.", "recommend": "z"})
        self.ds("review", 10)
        (self.wt / "slice-11.txt").write_text("fixed\n")
        self.git(self.wt, "commit", "-qam", "Fix the slice")
        self.ds("review", 10)
        self.assertEqual(self.ds("finish", 10, "done").returncode, 0)
        out = next((self.notes / "review").glob("findings-*.json"))
        data = json.loads(out.read_text())
        data["findings"][1]["kind"] = "improvement"
        out.write_text(json.dumps(data))
        self.assertIn("fixer subagent", self.ds("review", 10).stdout)
        self.assertEqual((self.status()["step"], self.status()["state"]), ("review", "running"))
        self.assertEqual(self.ds("finish", 10, "done").returncode, 2)
        (self.wt / "slice-12.txt").write_text("renamed\n")
        self.git(self.wt, "commit", "-qam", "Rename")
        runs = self.gate_runs()
        reviewed = self.git(self.wt, "rev-parse", "HEAD~1")
        r = self.ds("review", 10)
        self.assertIn("reviewer subagent", r.stdout)
        self.assertNotIn("review done", r.stdout)
        self.assertIn(f"Everything up to {reviewed} is reviewed already", self.brief())
        self.assertEqual(self.ds("finish", 10, "done").returncode, 2)
        self.findings({"kind": "bug", "path": "slice-12.txt", "line": 1, "finding": "Broke it.", "fails": "x"})
        self.assertIn("fixer subagent", self.ds("review", 10).stdout)
        (self.wt / "slice-12.txt").write_text("mended\n")
        self.git(self.wt, "commit", "-qam", "Mend the rename")
        r = self.ds("review", 10)
        self.assertIn("review done: 1 finding(s) fixed, 1 judgement call(s) left", r.stdout)
        self.assertEqual(self.gate_runs(), runs + 2)
        self.assertEqual(self.ds("finish", 10, "done").returncode, 0)
        body = self.load()["pulls"][0]["body"]
        self.assertIn("Split. Recommend: z", body)
        self.assertNotIn("Rename.", body)

    def test_the_spec_pr_lists_the_slices_left_to_a_person(self):
        self.load()["issues"]["13"] = dict(self.issue(13, "Pick the plan", "## Parent\n\n#10\n"), labels=["ready-for-hitl"])
        self.save()
        self.ds("review", 10)
        self.findings()
        self.ds("review", 10)
        r = self.ds("finish", 10, "done")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("## By hand\n\n- #13 Pick the plan", self.load()["pulls"][0]["body"])

    def test_a_fixer_that_declines_every_finding_ends_the_review(self):
        self.ds("review", 10)
        self.findings({"kind": "bug", "path": "slice-11.txt", "line": 1, "finding": "One.", "fails": "x",
                       "declined": "it is right"})
        r = self.ds("review", 10)
        self.assertIn("review done: 0 finding(s) fixed, 1 judgement call(s) left", r.stdout)

    def test_a_finding_the_fixer_declines_goes_to_the_operator(self):
        self.ds("review", 10)
        bug = {"kind": "bug", "path": "slice-11.txt", "line": 1, "fails": "x"}
        self.findings(dict(bug, finding="One."), dict(bug, finding="Two."), dict(bug, finding="Three."))
        self.ds("review", 10)
        out = next((self.notes / "review").glob("findings-*.json"))
        data = json.loads(out.read_text())
        data["findings"][2]["declined"] = "it is how the spec asks for it"
        out.write_text(json.dumps(data))
        (self.wt / "slice-11.txt").write_text("fixed\n")
        self.git(self.wt, "commit", "-qam", "Fix the slice")
        r = self.ds("review", 10)
        self.assertIn("review done: 2 finding(s) fixed, 1 judgement call(s) left", r.stdout)
        self.assertEqual(self.ds("finish", 10, "done").returncode, 0)
        self.assertIn("Declined by the fixer: Three. (it is how the spec asks for it)", self.load()["pulls"][0]["body"])

    def test_review_runs_again_once_head_moves_past_the_reviewed_head(self):
        self.ds("review", 10)
        self.assertNotIn("is reviewed already", self.brief())
        self.findings({"kind": "judgement", "path": "slice-12.txt", "line": 1, "finding": "Rename.", "recommend": "y"})
        self.assertIn("review done", self.ds("review", 10).stdout)
        reviewed = self.git(self.wt, "rev-parse", "HEAD")
        (self.wt / "late.txt").write_text("x\n")
        self.git(self.wt, "add", "late.txt")
        self.git(self.wt, "commit", "-qm", "Add a late slice")
        self.assertEqual(self.ds("finish", 10, "done").returncode, 2)
        self.assertIn("reviewer subagent", self.ds("review", 10).stdout)
        self.assertIn(f"Everything up to {reviewed} is reviewed already", self.brief())
        self.findings()
        self.assertIn("1 judgement call(s) left", self.ds("review", 10).stdout)

    def test_review_verifies_the_merged_head_before_the_reviewer(self):
        (self.repo / "RED").write_text("x\n")
        self.git(self.repo, "add", "RED")
        self.git(self.repo, "commit", "-qm", "Break main")
        self.git(self.repo, "push", "-q", "origin", "main")
        runs = self.gate_runs()
        r = self.ds("review", 10)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertNotIn("reviewer subagent", r.stdout)
        self.assertEqual(self.gate_runs(), runs + 1)

    def test_a_clean_review_needs_no_fixer(self):
        self.ds("review", 10)
        self.findings()
        r = self.ds("review", 10)
        self.assertIn("review done: 0", r.stdout)

    def test_finish_refuses_before_the_review_is_done(self):
        r = self.ds("finish", 10, "done")
        self.assertEqual(r.returncode, 2)
        self.assertIn("review has not finished", r.stderr)

    def test_ask_stops_the_run_with_the_question_on_the_spec(self):
        r = self.ds("ask", 10, "CSV or XLSX?")
        self.assertEqual(r.returncode, 3)
        self.assertIn("drive-spec asks: CSV or XLSX?", self.comments(10)[-1])
        self.assertEqual(self.ds("next", 10).stdout.strip(), "drive-spec build 10")
        st = self.status()
        self.assertEqual((st["state"], st["question"], st["question_blocking"]), ("waiting", "CSV or XLSX?", True))
        dispatch = ds.HERE.parent / "dispatch" / "dispatch"
        env = dict({k: v for k, v in self.env.items() if k not in ("HERDR_ENV", "REX_SESSION")},
                   XDG_STATE_HOME=str(self.tmp / "state"), DISPATCH_MUX="")
        rows = json.loads(subprocess.run([sys.executable, str(dispatch), "--repo", str(self.repo), "status", "--json"],
                                         cwd=self.repo, env=env, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(next(r for r in rows if str(r["spec"]) == "10")["attention"], "ASK")


if __name__ == "__main__":
    unittest.main()
