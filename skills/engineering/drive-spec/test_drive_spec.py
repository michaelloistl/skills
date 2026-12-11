"""Tests for the drive-spec script. Run: PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s skills/engineering/drive-spec"""

import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).with_name("drive-spec")
loader = importlib.machinery.SourceFileLoader("drive_spec", str(SCRIPT))
ds = importlib.util.module_from_spec(importlib.util.spec_from_loader("drive_spec", loader))
loader.exec_module(ds)


def issue(n, parent=None, blocked=(), state="open", labels=(), title=None, extra=""):
    body = f"## What\n\nSlice {n}.\n{extra}"
    if parent is not None:
        body += f"\n## Parent\n\n#{parent}\n"
    if blocked:
        body += "\n## Blocked by\n\n" + "\n".join(f"- #{b}" for b in blocked) + "\n"
    return {"number": n, "title": title or f"Slice {n}", "body": body, "state": state,
            "pull_request": None, "labels": list(labels)}


SPEC = {"number": 10, "title": "Export reports", "body": "## Problem\n\nNo export.\n", "state": "open"}


def plan(issues, heads=(), prs=(), **kw):
    return ds.build_plan(SPEC, issues, list(heads), list(prs), **kw)


def numbers(p):
    return [s["number"] for s in p["slices"]]


def states(p):
    return {s["number"]: s["state"] for s in p["slices"]}


class NetworkRetry(unittest.TestCase):
    def setUp(self):
        self.calls, self.sleeps = [], []
        self.answers = []
        real_run, real_sleep = ds.subprocess.run, ds.time.sleep

        def run(cmd, **kw):
            self.calls.append((cmd, kw.get("timeout")))
            answer = self.answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return subprocess.CompletedProcess(cmd, answer[0], answer[1], answer[2])

        ds.subprocess.run, ds.time.sleep = run, self.sleeps.append
        self.addCleanup(setattr, ds.subprocess, "run", real_run)
        self.addCleanup(setattr, ds.time, "sleep", real_sleep)

    def test_a_push_retries_a_refusal_then_succeeds_with_backoff(self):
        self.answers = [(128, "", "fatal: unable to access: Failed to connect: Connection refused"),
                        (128, "", "fatal: unable to access: gnutls_handshake() failed"), (0, "ok", "")]
        self.assertEqual(ds.git("/w", "push", "origin", "HEAD"), "ok")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual({t for _, t in self.calls}, {ds.NETWORK_TIMEOUT})
        self.assertEqual(self.sleeps, [2, 4])

    def test_a_push_is_not_retried_after_a_reset(self):
        self.answers = [(128, "", "fatal: unable to access: Connection reset by peer")]
        with self.assertRaises(ds.Failed):
            ds.git("/w", "push", "origin", "HEAD")
        self.assertEqual((len(self.calls), self.sleeps), (1, []))

    def test_a_posted_comment_is_not_retried_after_a_timeout(self):
        self.answers = [subprocess.TimeoutExpired(["gh"], 60)]
        with self.assertRaises(ds.Failed):
            ds.gh("repos/acme/app/issues/1/comments", "-f", "body=hi", "--silent")
        self.assertEqual((len(self.calls), self.sleeps), (1, []))

    def test_a_patch_is_not_retried_after_a_reset_or_a_timeout_message(self):
        for stderr in ("read: connection reset by peer", "net/http: request canceled (Client.Timeout exceeded)"):
            self.calls, self.sleeps = [], []
            self.answers = [(1, "", stderr)]
            with self.assertRaises(ds.Failed):
                ds.gh("-X", "PATCH", "repos/acme/app/pulls/2", "-f", "body=x", "--silent")
            self.assertEqual((len(self.calls), self.sleeps), (1, []))

    def test_a_write_retries_failures_before_the_request_is_sent(self):
        self.answers = [(1, "", "dial tcp: lookup api.github.com: no such host"),
                        (1, "", "net/http: TLS handshake timeout"), (0, "{}", "")]
        self.assertEqual(ds.gh("-X", "DELETE", "repos/acme/app/issues/1/labels/x", "--silent"), "{}")
        self.assertEqual((len(self.calls), self.sleeps), (3, [2, 4]))

    def test_a_read_with_fields_and_an_explicit_get_keeps_the_full_retry_list(self):
        self.answers = [(1, "", "read: connection reset by peer"), (0, "[]", "")]
        self.assertEqual(ds.gh("--method", "GET", "repos/acme/app/issues", "-f", "state=all"), "[]")
        self.assertEqual(len(self.calls), 2)

    def test_what_counts_as_a_write(self):
        for cmd in (["gh", "api", "-XPOST", "x"], ["gh", "api", "--method=put", "x"], ["gh", "api", "x", "-F", "a=1"],
                    ["gh", "api", "x", "--input", "-"], ["gh", "api", "x", "--raw-field=a=1"],
                    ["git", "-C", "/w", "push", "origin"]):
            self.assertTrue(ds.writes(cmd), cmd)
        for cmd in (["gh", "api", "x"], ["gh", "api", "-X", "GET", "x", "-f", "a=1"], ["gh", "api", "x", "--jq", ".a"],
                    ["git", "-C", "/w", "fetch", "origin"]):
            self.assertFalse(ds.writes(cmd), cmd)

    def test_gh_api_retries_a_timeout_and_gives_up_after_three_tries(self):
        self.answers = [subprocess.TimeoutExpired(["gh"], 60)] * 3
        with self.assertRaises(ds.Failed) as e:
            ds.gh("repos/acme/app/issues/1")
        self.assertIn("3 tries", str(e.exception))
        self.assertEqual(len(self.calls), 3)

    def test_a_refused_fetch_retries(self):
        self.answers = [(128, "", "ssh: connect to host github.com port 22: Connection refused"), (0, "", "")]
        ds.git("/w", "fetch", "--quiet", "origin")
        self.assertEqual(len(self.calls), 2)

    def test_a_rejected_push_fails_at_once(self):
        self.answers = [(1, "", "! [rejected] HEAD -> main (non-fast-forward)")]
        with self.assertRaises(ds.Failed):
            ds.git("/w", "push", "origin", "HEAD")
        self.assertEqual((len(self.calls), self.sleeps), (1, []))

    def test_a_local_command_never_retries_and_keeps_its_timeout(self):
        self.answers = [(128, "", "fatal: Connection reset by peer")]
        with self.assertRaises(ds.Failed):
            ds.git("/w", "merge", "--ff-only", "origin/main")
        self.assertEqual(self.calls, [(["git", "-C", "/w", "merge", "--ff-only", "origin/main"], 120)])

    def test_a_local_timeout_is_not_retried(self):
        self.answers = [subprocess.TimeoutExpired(["git"], 120)]
        with self.assertRaises(ds.Failed):
            ds.git("/w", "status")
        self.assertEqual(len(self.calls), 1)


class PrCreate(unittest.TestCase):
    """A PR create GitHub answers with a 5xx or an empty reply: the open PR for the head is taken, else retried."""

    def setUp(self):
        self.posts, self.sleeps, self.answers, self.found = [], [], [], []
        real_gh, real_sleep = ds.gh, ds.time.sleep

        def gh(*args):
            self.posts.append(args)
            answer = self.answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        ds.gh, ds.time.sleep = gh, self.sleeps.append
        self.addCleanup(setattr, ds, "gh", real_gh)
        self.addCleanup(setattr, ds.time, "sleep", real_sleep)
        self.run_ = types.SimpleNamespace(repo="acme/app", prs=lambda state, base, head: list(self.found))

    def create(self):
        return ds.create_pr(self.run_, "main", "agent/issue-11-x", "-f", "title=T")

    def test_a_5xx_after_github_made_the_pr_takes_the_open_one(self):
        self.answers = [ds.Failed("gh api repos/acme/app/pulls: HTTP 502: Bad Gateway")]
        self.found = [{"number": 7, "url": "https://github.com/acme/app/pull/7"}]
        self.assertEqual(self.create(), {"number": 7, "url": "https://github.com/acme/app/pull/7"})
        self.assertEqual((len(self.posts), self.sleeps), (1, []))

    def test_an_empty_reply_with_no_pr_open_retries_with_backoff(self):
        self.answers = [ds.Failed("gh api: unexpected end of JSON input"),
                        ds.Failed("gh api: Server Error (HTTP 500)"),
                        '{"number": 8, "url": "u"}']
        self.assertEqual(self.create(), {"number": 8, "url": "u"})
        self.assertEqual(self.sleeps, [5, 10])
        self.assertIn("head=agent/issue-11-x", self.posts[-1])

    def test_gives_up_after_about_five_minutes(self):
        self.answers = [ds.Failed("gh api: HTTP 503: Service Unavailable")] * 20
        with self.assertRaises(ds.Failed) as e:
            self.create()
        self.assertIn("none is open", str(e.exception))
        self.assertGreaterEqual(sum(self.sleeps), 300)
        self.assertLess(sum(self.sleeps), 360)

    def test_a_4xx_fails_at_once(self):
        self.answers = [ds.Failed("gh api: HTTP 422: Validation Failed")]
        with self.assertRaises(ds.Failed):
            self.create()
        self.assertEqual((len(self.posts), self.sleeps), (1, []))


class AdrAmendment(unittest.TestCase):
    OLD = "# 0001\n\n**Status**: Accepted\n\n## Context\n\nPhones.\n\n## Decision\n\nOne row.\n\n## Consequences\n\nFew.\n"

    def test_what_amends_an_adr(self):
        self.assertTrue(ds.amends(self.OLD, self.OLD.replace("One row.", "Two rows.")))
        self.assertTrue(ds.amends(self.OLD, self.OLD.replace("**Status**: Accepted", "**Status**: Accepted\n"
                                                             "**Amended**: 2026-12-11 — two rows")))
        self.assertTrue(ds.amends(self.OLD, self.OLD + "\n## Amendment — 2026-12-11\n\nTwo rows.\n"))
        self.assertFalse(ds.amends(self.OLD, self.OLD.replace("Phones.", "Phones, at 375px.")))
        self.assertFalse(ds.amends(self.OLD, self.OLD.replace("Few.", "Fewer.")))
        self.assertFalse(ds.amends(self.OLD, self.OLD.replace("One row.", "One\nrow.")))


class Parsing(unittest.TestCase):
    def test_parent_is_first_ref_in_its_section(self):
        body = "## What\n\nSee #99.\n\n## Parent\n\n#10 (and #11)\n\n## Blocked by\n\n#3\n"
        self.assertEqual(ds.parent_of(body), 10)

    def test_no_parent_section(self):
        self.assertIsNone(ds.parent_of("Mentions #10 but has no section."))

    def test_blockers_stop_at_next_heading(self):
        body = "## Blocked by\n\n- #3\n- #1\n\n## Notes\n\n#7\n"
        self.assertEqual(ds.blockers_of(body), [1, 3])

    def test_subheading_stays_in_section(self):
        body = "## Blocked by\n\n### Hard\n- #4\n"
        self.assertEqual(ds.blockers_of(body), [4])

    def test_crlf_bodies(self):
        self.assertEqual(ds.parent_of("## Parent\r\n\r\n#10\r\n"), 10)

    def test_heading_case_and_trailing_hashes(self):
        self.assertEqual(ds.blockers_of("## BLOCKED BY ##\n#5\n"), [5])

    def test_prose_refs_under_blocked_by_are_not_blockers(self):
        body = ("## Blocked by\n\n- #568 (duplicate hardware Tag row): same section of the door's Properties.\n\n"
                "#570 removes the Hardware Slot's own Materials section from the same component. "
                "The two can land in either order; expect a small conflict.\n\n## Files likely touched\n")
        self.assertEqual(ds.blockers_of(body), [568])

    def test_refs_inside_a_sentence_are_not_blockers(self):
        body = "## Blocked by\n\nNone, though #7 touches the same file.\n- see #8 first\n#9: lands first\n"
        self.assertEqual(ds.blockers_of(body), [])

    def test_a_list_item_names_its_leading_run_of_refs(self):
        body = "## Blocked by\n\n- #3, #4 and #5: the schema, unlike #6\n* [ ] #7 & #8\n1. #9\n  + #10\n"
        self.assertEqual(ds.blockers_of(body), [3, 4, 5, 7, 8, 9, 10])

    def test_a_bare_line_of_only_refs(self):
        self.assertEqual(ds.blockers_of("## Blocked by\n\n#3, #4 and #5\n"), [3, 4, 5])

    def test_blocked_by_line_anywhere_in_the_body(self):
        body = "Blocked by: #3, #4\n\n## What\n\n**Blocked by:** #5 (see #6)\nNot blocked by: #7\n"
        self.assertEqual(ds.blockers_of(body), [3, 4, 5])

    def test_none_names_no_blockers(self):
        self.assertEqual(ds.blockers_of("## Blocked by\n\nNone (can start immediately)\n"), [])

    def test_a_repo_qualified_ref_names_a_blocker_in_that_repo(self):
        body = ("## Blocked by\n\n* acme/app#4244 (native blocked-by link set).\n- Acme/App#3, #4 and acme/app#5: x\n"
                "* PR acme/app#9 merged first.\n\nBlocked by: acme/app#6\n")
        self.assertEqual(ds.blockers_of(body, "acme/app"), [3, 4, 5, 6, 4244])

    def test_a_ref_into_another_repo_is_not_a_blocker_here(self):
        body = "## Blocked by\n\n- other/lib#3\n- acme/app#4, other/lib#5\n"
        self.assertEqual(ds.blockers_of(body, "acme/app"), [4])
        self.assertEqual(ds.blockers_of(body), [3, 4, 5])

    def test_repo_slug(self):
        for url in ["git@github.com:acme/app.git", "https://github.com/acme/app.git/",
                    "http://local_proxy@127.0.0.1:1234/git/acme/app"]:
            self.assertEqual(ds.repo_slug(url + "\n"), "acme/app")


class Refusals(unittest.TestCase):
    def test_spec_with_a_parent(self):
        spec = dict(SPEC, body="## Parent\n\n#1\n")
        p = ds.build_plan(spec, [issue(11, parent=10)], [], [])
        self.assertIn("## Parent of its own (#1)", p["refuse"])

    def test_no_tracer_bullets(self):
        p = plan([issue(11, parent=12, extra="Related to #10.")])
        self.assertIn("no tracer-bullets", p["refuse"])

    def test_pull_request(self):
        p = ds.build_plan(dict(SPEC, pull_request={"url": "x"}), [], [], [])
        self.assertIn("pull request", p["refuse"])

    def test_cycle_names_only_its_members(self):
        p = plan([issue(11, 10, [12]), issue(12, 10, [11]), issue(13, 10, [12]), issue(14, 10)])
        self.assertEqual(p["cycle"], [11, 12])
        self.assertEqual(p["refuse"], "blockers form a cycle: #11, #12")

    def test_self_block_is_a_cycle(self):
        p = plan([issue(11, 10, [11])])
        self.assertEqual(p["cycle"], [11])


class Order(unittest.TestCase):
    def test_lowest_number_first_among_ready(self):
        p = plan([issue(14, 10), issue(12, 10, [14]), issue(13, 10), issue(11, 10, [13])])
        self.assertEqual(numbers(p), [13, 11, 14, 12])

    def test_closed_slices_take_part(self):
        p = plan([issue(12, 10, [11]), issue(11, 10, state="closed")])
        self.assertEqual(numbers(p), [11, 12])

    def test_blockers_outside_the_spec_leave_the_order_alone_and_are_listed(self):
        p = plan([issue(11, 10, [3])], outside_states={3: "closed"})
        self.assertEqual(p["slices"][0]["blockers"], [])
        self.assertEqual(p["slices"][0]["external_blockers"], [3])
        self.assertIn("outside the spec: #3 closed (for #11)", ds.render(p))

    def test_a_slice_mentioned_in_blocked_by_prose_does_not_order(self):
        p = plan([issue(11, 10, extra="\n## Blocked by\n\n- #5 (the row)\n\n#13 touches the same file.\n"),
                  issue(13, 10)], outside_states={5: "closed"})
        self.assertEqual(numbers(p), [11, 13])
        self.assertEqual(p["slices"][0]["blockers"], [])

    def test_mention_without_parent_is_not_a_slice(self):
        p = plan([issue(11, 10), issue(12, extra="See #10.")])
        self.assertEqual(numbers(p), [11])

    def test_slice_of_a_spec_with_a_longer_number(self):
        p = plan([issue(11, 10), issue(12, 100)])
        self.assertEqual(numbers(p), [11])

    def test_native_sub_issue_without_parent_section_is_a_slice(self):
        p = plan([issue(11, 10), dict(issue(15, blocked=[11]), parent=10), dict(issue(16), parent=99)])
        self.assertEqual(numbers(p), [11, 15])
        self.assertEqual(p["slices"][1]["blockers"], [11])

    def test_native_sub_issues_alone_make_a_spec(self):
        p = plan([dict(issue(11), parent=10), dict(issue(12, blocked=[11]), parent=10)])
        self.assertEqual((p["refuse"], numbers(p)), (None, [11, 12]))


class States(unittest.TestCase):
    HEADS = ["agent/local-spec-10-export-reports", "agent/issue-12-wire-route",
             "agent/issue-13-button", "agent/issue-11-serializer", "agent/issue-1-other"]
    PRS = [{"number": 40, "head": "agent/issue-12-wire-route"}]

    def test_precedence(self):
        p = plan([issue(11, 10, state="closed"), issue(12, 10), issue(13, 10), issue(14, 10)],
                 self.HEADS, self.PRS)
        self.assertEqual(states(p), {11: "closed", 12: "open-pr", 13: "in-flight", 14: "todo"})
        self.assertEqual(p["slices"][1]["pr"], 40)
        self.assertEqual(p["slices"][2]["branch"], "agent/issue-13-button")
        self.assertIsNone(p["slices"][0]["branch"])
        self.assertEqual(p["spec_branch"], "agent/local-spec-10-export-reports")

    def test_issue_number_prefix_does_not_collide(self):
        p = plan([issue(1, 10)], ["agent/issue-11-serializer"])
        self.assertEqual(states(p), {1: "todo"})

    def test_held_only_in_cloud(self):
        issues = [issue(11, 10, labels=["needs:desktop"]), issue(12, 10, state="closed", labels=["needs:desktop"])]
        self.assertEqual(states(plan(issues, held_label="needs:desktop", cloud=True)), {11: "held", 12: "closed"})
        self.assertEqual(states(plan(issues, held_label="needs:desktop", cloud=False)), {11: "todo", 12: "closed"})

    def test_deferred_slice_leaves_the_plan(self):
        p = plan([issue(11, 10, labels=["agent:deferred"]), dict(issue(12, 10, [11]), parent=10)])
        self.assertEqual((numbers(p), p["deferred"]), ([12], [11]))
        self.assertIn("deferred (agent:deferred, ships in its own PR, not built): #11", ds.render(p))

    def test_two_spec_branches_fail(self):
        with self.assertRaises(ds.Failed):
            plan([issue(11, 10)], ["agent/local-spec-10-a", "agent/local-spec-10-b"])


class OutsideBlockers(unittest.TestCase):
    def test_an_open_blocker_outside_the_spec_makes_the_slice_wait(self):
        p = plan([issue(11, 10, [3]), issue(12, 10, [11])], outside_states={3: "open"})
        self.assertEqual(states(p), {11: "waiting", 12: "todo"})
        self.assertEqual((p["slices"][0]["waiting_on"], p["slices"][1]["waiting_on"]), ([3], []))
        text = ds.render(p)
        self.assertIn("#11  waiting      Slice 11  waits on #3", text)
        self.assertIn("outside the spec: #3 open (for #11)", text)

    def test_a_closed_blocker_outside_the_spec_lets_the_slice_build(self):
        p = plan([issue(11, 10, [3])], outside_states={3: "closed"})
        self.assertEqual((states(p), p["slices"][0]["waiting_on"]), ({11: "todo"}, []))

    def test_a_blocker_whose_state_is_unknown_is_open(self):
        self.assertEqual(states(plan([issue(11, 10, [3])])), {11: "waiting"})

    def test_native_dependencies_are_blockers(self):
        p = plan([issue(11, 10), issue(12, 10)], native_blockers={11: [12], 12: [4]}, outside_states={4: "open"})
        self.assertEqual(numbers(p), [12, 11])
        self.assertEqual(p["slices"][1]["blockers"], [12])
        self.assertEqual((p["slices"][0]["external_blockers"], p["slices"][0]["state"]), ([4], "waiting"))

    def test_repo_qualified_body_blockers_join_native_ones(self):
        body = "\n## Blocked by\n\n* acme/app#12 (native blocked-by link set).\n* other/lib#5\n"
        p = plan([issue(11, 10, extra=body), issue(12, 10), issue(13, 10, extra="\n## Blocked by\n\n* acme/app#3\n")],
                 native_blockers={11: [4], 13: [11]}, outside_states={3: "closed", 4: "open"}, repo="acme/app")
        self.assertEqual(numbers(p), [12, 11, 13])
        by = {s["number"]: s for s in p["slices"]}
        self.assertEqual((by[11]["blockers"], by[11]["external_blockers"], by[11]["state"]), ([12], [4], "waiting"))
        self.assertEqual((by[13]["blockers"], by[13]["external_blockers"], by[13]["state"]), ([11], [3], "todo"))

    def test_waiting_comes_after_closed_and_held_and_before_branch_states(self):
        heads = ["agent/local-spec-10-x", "agent/issue-12-a", "agent/issue-13-b"]
        prs = [{"number": 40, "head": "agent/issue-12-a"}]
        p = plan([issue(11, 10, [3], state="closed"), issue(12, 10, [3]), issue(13, 10, [3]),
                  issue(14, 10, [3], labels=["needs:desktop"])], heads, prs, outside_states={3: "open"},
                 held_label="needs:desktop", cloud=True)
        self.assertEqual(states(p), {11: "closed", 12: "waiting", 13: "waiting", 14: "held"})
        self.assertEqual((p["slices"][1]["branch"], p["slices"][2]["branch"]), ("agent/issue-12-a", "agent/issue-13-b"))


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

GATE = 'echo run >> "$COUNTER"; test ! -f RED'
NONE = "Deviations: none\nUnverified: none"
HELD_GATE = ('echo run >> "$COUNTER"; sleep 60 & echo $! > "$FIX/held.pid"; '
             'while [ ! -f "$FIX/go" ]; do sleep 0.05; done; kill $!; test ! -f RED')


def wait_for_pid(f):
    for _ in range(200):
        if f.exists() and f.read_text().strip():
            return int(f.read_text())
        time.sleep(0.05)
    raise AssertionError(f"nothing wrote {f}")


def assert_gone(case, pid):
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
        if state.strip().startswith("Z"):
            return
        time.sleep(0.05)
    case.fail(f"pid {pid} still runs")


def scrubbed():
    """This process's env without the multiplexer it may run inside: each test says which it is in."""
    return {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "REX_")) and k != "DISPATCH_MUX"}


class PaneRecord(unittest.TestCase):
    """`status.sh` records the pane it writes from, and its multiplexer."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="status-sh-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.env = dict(scrubbed(), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "init", "-q", str(self.repo)], env=self.env, check=True)

    def write(self, **env):
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "step=build"], cwd=self.repo,
                       env=dict(self.env, **env), check=True)
        st = json.loads((self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").read_text())
        return st.get("pane"), st.get("mux"), st.get("herdr_pane")

    def test_a_herdr_pane(self):
        self.assertEqual(self.write(HERDR_PANE_ID="p1", REX_BLOCK="block:1"), ("p1", "herdr", None))

    def test_a_rex_block(self):
        self.assertEqual(self.write(REX_BLOCK="block:1"), ("block:1", "rex", None))

    def test_neither_keeps_the_previous_pane(self):
        self.write(REX_BLOCK="block:1")
        self.assertEqual(self.write(), ("block:1", "rex", None))

    def test_a_pane_replaces_a_legacy_herdr_pane(self):
        status = self.repo / ".git" / "drive-spec" / "status"
        status.mkdir(parents=True)
        (status / "spec-10.json").write_text(json.dumps({"spec": 10, "herdr_pane": "p1"}))
        self.assertEqual(self.write(), (None, None, "p1"))
        self.assertEqual(self.write(REX_BLOCK="block:1"), ("block:1", "rex", None))


class Cli(unittest.TestCase):
    """The script end to end: real git against a bare origin, a fake `gh` holding the tracker."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="drive-spec-test-")).resolve()
        self.addCleanup(self.reap)
        self.origin = self.tmp / "origin.git"
        self.repo = self.tmp / "repo"
        self.counter = self.tmp / "gate-runs"
        (self.tmp / "bin").mkdir()
        gh = self.tmp / "bin" / "gh"
        gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        gh.chmod(0o755)
        self.env = dict(scrubbed(), PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}", FIX=str(self.tmp),
                        COUNTER=str(self.counter), DRIVE_SPEC_POLL_SECONDS="0",
                        DRIVE_SPEC_VERIFY_LOCK=str(self.tmp / "verify.lock"), CLAUDE_CODE_REMOTE="false",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                        GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(self.tmp, "clone", "-q", str(self.origin), str(self.repo))
        self.commit(self.repo, "README", "hello\n", "Start")
        self.git(self.repo, "push", "-q", "origin", "main", "main:agent/local-spec-10-export")
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE}))
        with open(self.repo / ".git" / "info" / "exclude", "a") as f:
            f.write(".claude/\n")
        self.spec_wt = self.repo / ".claude" / "worktrees" / "spec-10"
        self.git(self.repo, "worktree", "add", "-q", str(self.spec_wt), "-b", "agent/local-spec-10-export",
                 "origin/agent/local-spec-10-export")
        self.wt = self.slice(11, "serializer")
        self.commit(self.wt, "a.txt", "a\n", "Add the serializer")
        self.state = {
            "origin": str(self.origin), "calls": [], "pulls": [], "comments": [],
            "issues": {
                "10": self.issue(10, "Export reports", "## Problem\n\nNo export.\n"),
                "11": self.issue(11, "Create the serializer", "## Parent\n\n#10\n", ["agent:in-progress"]),
                "12": self.issue(12, "Wire the route", "## Parent\n\n#10\n\n## Blocked by\n\n#11\n"),
            },
        }
        self.save()

    def reap(self):
        (self.tmp / "go").write_text("")
        own, under = os.getpgrp(), str(self.tmp)
        left = [pid for pid, (_, state, cwd, cmd) in ds.process_tree().items()
                if pid != os.getpid() and state not in "ZX" and (under in cmd or (cwd or "").startswith(under))]
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid in left:
                try:
                    if os.getpgid(pid) == own:
                        os.kill(pid, sig)
                    else:
                        os.killpg(os.getpgid(pid), sig)
                except ProcessLookupError:
                    pass
            if sig == signal.SIGTERM and left:
                time.sleep(0.2)
        for pid in left:
            assert_gone(self, pid)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def issue(self, n, title, body, labels=()):
        return {"number": n, "title": title, "body": body, "state": "open", "labels": list(labels)}

    def slice(self, m, slug):
        wt = self.repo / ".claude" / "worktrees" / f"issue-{m}"
        self.git(self.repo, "worktree", "add", "-q", str(wt), "-b", f"agent/issue-{m}-{slug}", "agent/local-spec-10-export")
        return wt

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, cwd, name, text, message):
        (Path(cwd) / name).write_text(text)
        self.git(cwd, "add", name)
        self.git(cwd, "commit", "-q", "-m", message)
        return self.git(cwd, "rev-parse", "HEAD")

    def save(self):
        """Write the tracker, stamping every issue the test changed as updated now, as GitHub would."""
        try:
            before = json.loads((self.tmp / "gh.json").read_text())["issues"]
        except (OSError, ValueError, KeyError):
            before = {}
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for n, i in self.state["issues"].items():
            if {k: v for k, v in i.items() if k != "updated_at"} != \
                    {k: v for k, v in before.get(n, {}).items() if k != "updated_at"}:
                i["updated_at"] = stamp
        (self.tmp / "gh.json").write_text(json.dumps(self.state))

    def gh_state(self):
        return json.loads((self.tmp / "gh.json").read_text())

    def run_ds(self, *args, cwd=None):
        return subprocess.run([str(SCRIPT), *args], cwd=cwd or self.repo, capture_output=True, text=True,
                              env=self.env)

    def gate_runs(self):
        return len(self.counter.read_text().splitlines()) if self.counter.exists() else 0

    def origin_sha(self, ref):
        return self.git(self.tmp, "--git-dir", str(self.origin), "rev-parse", ref)

    def comments(self, n):
        return [c["body"] for c in self.gh_state()["comments"] if c["issue"] == n]

    def status_file(self):
        return json.loads((self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").read_text())

    def edit_state(self, fn):
        self.state = self.gh_state()
        fn(self.state)
        self.save()

    def qa_done(self, failed=0):
        head = self.origin_sha("agent/local-spec-10-export")[:12]
        self.edit_state(lambda st: st["comments"].append(
            {"id": 990, "issue": 101, "body": f"qa-pr done at {head}: 5 passed, {failed} failed, 1 not verified."}))

    def land_11(self):
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 0, out.stderr)
        out = self.run_ds("land", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)

    def advance_spec(self, name, text):
        """Another slice lands on the spec branch."""
        work = self.tmp / f"other-{name}"
        self.git(self.tmp, "clone", "-q", "-b", "agent/local-spec-10-export", str(self.origin), str(work))
        self.commit(work, name, text, f"Add {name}")
        self.git(work, "push", "-q", "origin", "agent/local-spec-10-export")


class Plan(Cli):
    def test_json(self):
        self.state["sub_issues"] = [11, 15]
        self.state["issues"]["15"] = self.issue(15, "Add the button", "## What\n\nA button.\n")
        self.state["issues"]["11"]["labels"].append("needs:desktop")
        self.save()
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"localOnly": {"label": "needs:desktop"}}))
        self.env["CLAUDE_CODE_REMOTE"] = "true"
        out = self.run_ds("plan", "#10", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        p = json.loads(out.stdout)
        self.assertEqual(p["spec_branch"], "agent/local-spec-10-export")
        self.assertEqual([(s["number"], s["state"]) for s in p["slices"]], [(11, "held"), (12, "todo"), (15, "todo")])

    def test_text_from_inside_a_worktree(self):
        self.git(self.wt, "push", "-q", "origin", "agent/issue-11-serializer")
        out = self.run_ds("plan", "10", cwd=self.wt)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#11  in-flight    Create the serializer", out.stdout)
        self.assertIn("#12  todo         Wire the route  after #11", out.stdout)

    def test_refusal_exits_2(self):
        self.state["issues"]["10"]["body"] = "## Parent\n\n#1\n"
        self.save()
        out = self.run_ds("plan", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("refuse: #10 has a ## Parent of its own", out.stdout)

    def test_tracker_failure_is_loud(self):
        (self.tmp / "bin" / "gh").write_text("#!/bin/sh\necho 'HTTP 401' >&2; exit 1\n")
        out = self.run_ds("plan", "10")
        self.assertEqual(out.returncode, 1)
        self.assertIn("HTTP 401", out.stderr)


class IssueCache(Cli):
    def lists(self):
        return [c for c in self.gh_state()["calls"] if "/issues?state=all" in c]

    def test_discovery_never_lists_every_issue(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        self.edit_state(lambda st: st["issues"].update({"13": self.issue(13, "Add the button", "## Parent\n\n#10\n")}))
        out = self.run_ds("plan", "10")
        self.assertIn("#13", out.stdout)
        self.assertTrue(all("since=" in c for c in self.lists()))
        self.assertEqual(len([c for c in self.gh_state()["calls"] if "search/issues" in c]), 2)

    def test_an_issue_last_updated_long_ago_is_found_by_search(self):
        self.edit_state(lambda st: st["issues"]["12"].update(updated_at="2001-01-01T00:00:00Z"))
        out = self.run_ds("plan", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#12", out.stdout)

    def test_an_issue_written_before_search_indexes_it_is_found(self):
        self.edit_state(lambda st: st.update(search_lag=["12"]))
        out = self.run_ds("plan", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#12", out.stdout)

    def test_a_plan_outside_a_run_leaves_no_notes(self):
        self.run_ds("plan", "10")
        self.run_ds("plan", "10")
        self.assertFalse((self.repo / ".git" / "drive-spec" / "spec-10").exists())

    def test_a_native_sub_issue_stays_in_the_cache(self):
        url = "https://api.github.com/repos/acme/app/issues/10"
        self.edit_state(lambda st: st["issues"].update(
            {"13": dict(self.issue(13, "Add the button", "## What\n\nA button.\n"), parent_issue_url=url)}))
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        cached = json.loads((self.repo / ".git" / "drive-spec" / "spec-10" / "issues.json").read_text())["issues"]
        self.assertEqual(cached["13"]["parent"], 10)
        self.assertIn("#13", self.run_ds("plan", "10").stdout)

    def test_an_issue_edited_away_from_the_spec_leaves_the_plan(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        self.edit_state(lambda st: st["issues"]["12"].update(body="## Parent\n\n#99\n"))
        self.assertNotIn("#12", self.run_ds("plan", "10").stdout)


    def test_a_landed_slice_stays_closed_while_the_list_lags(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        before = dict(self.gh_state()["issues"]["11"], updated_at="2001-01-01T00:00:00Z")
        self.land_11()
        self.edit_state(lambda st: st.update(list_lag={"11": before}))
        out = self.run_ds("frontier", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#12", out.stdout)
        self.assertNotIn("#11", out.stdout)

    def test_the_list_starts_at_the_caches_fetch_time(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        fetched_at = json.loads((self.repo / ".git" / "drive-spec" / "spec-10" / "issues.json").read_text())["fetched_at"]
        self.run_ds("plan", "10")
        first, second = [re.search(r"since=(\S+)", c).group(1) for c in self.lists()]
        self.assertLess(first, fetched_at)
        self.assertEqual(second, fetched_at)

    def test_unchanged_reads_answer_304_and_changes_still_show(self):
        self.state["sub_issues"] = [11, 12]
        self.state["deps"] = {"12": [11]}
        self.save()
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        self.assertEqual(self.gh_state().get("not_modified", []), [])
        self.run_ds("plan", "10")
        stale = [e.split("/", 3)[3] for e in self.gh_state()["not_modified"]]
        self.assertIn("issues/10", stale)
        self.assertIn("issues/10/sub_issues", stale)
        self.assertIn("issues/12/dependencies/blocked_by", stale)
        self.assertTrue(any(e.startswith("pulls?") for e in stale))
        self.edit_state(lambda st: st["issues"]["11"].update(state="closed"))
        out = self.run_ds("plan", "10", "--json")
        slices = {s["number"]: s["state"] for s in json.loads(out.stdout)["slices"]}
        self.assertEqual(slices[11], "closed")
        self.assertEqual(slices[12], "todo")

    def test_an_unblocked_slice_stays_unblocked_while_the_list_lags(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        self.edit_state(lambda st: st["issues"]["11"]["labels"].append("agent:blocked"))
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.edit_state(lambda st: st["issues"]["11"].update(updated_at=now))
        self.assertEqual(self.run_ds("frontier", "10").returncode, 2)
        before = dict(self.gh_state()["issues"]["11"], updated_at="2001-01-01T00:00:00Z")
        self.assertEqual(self.run_ds("unblock", "10", "11").returncode, 0)
        self.edit_state(lambda st: st.update(list_lag={"11": before}))
        out = self.run_ds("frontier", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#11", out.stdout)


class SharedPlan(Cli):
    def notes(self):
        return self.repo / ".git" / "drive-spec" / "spec-10"

    def calls(self):
        return len(self.gh_state()["calls"])

    def test_a_plan_is_kept_and_reused_while_young(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        kept = json.loads((self.notes() / "plan.json").read_text())
        self.assertEqual([s["number"] for s in kept["plan"]["slices"]], [11, 12])
        before = self.calls()
        out = self.run_ds("plan", "10", "--json", "--max-age", "60")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), kept["plan"])
        self.assertEqual(self.calls(), before)
        self.run_ds("plan", "10", "--json", "--max-age", "0")
        self.assertGreater(self.calls(), before)

    def test_an_old_plan_is_reused_while_a_build_runs(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10")
        kept = json.loads((self.notes() / "plan.json").read_text())
        (self.notes() / "plan.json").write_text(json.dumps(dict(kept, at=0)))
        (self.notes() / "build.lock").write_text(str(os.getpid()))
        before = self.calls()
        self.run_ds("plan", "10", "--json", "--max-age", "60")
        self.assertEqual(self.calls(), before)
        (self.notes() / "build.lock").write_text("")
        self.run_ds("plan", "10", "--json", "--max-age", "60")
        self.assertGreater(self.calls(), before)

    def test_no_plan_is_kept_outside_a_run(self):
        out = self.run_ds("plan", "10", "--json", "--max-age", "60")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(self.notes().exists())


class Verify(Cli):
    def test_green_is_recorded_once_per_commit(self):
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, r"^green [0-9a-f]{12}\n$")
        again = self.run_ds("verify", "10", str(self.wt))
        self.assertIn("(already verified)", again.stdout)
        self.assertEqual(self.gate_runs(), 1)

    def test_red_exits_4_and_is_not_trusted(self):
        self.commit(self.wt, "RED", "", "Break the gate")
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 4)
        self.assertIn("red ", out.stdout)
        again = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(again.returncode, 4)
        self.assertIn("(already verified): a red verdict stands", again.stdout)
        self.assertEqual(self.gate_runs(), 1)

    def test_three_reds_in_a_row_refuse_until_start_clears_them(self):
        for n in range(3):
            self.commit(self.wt, "RED", str(n), f"Break the gate {n}")
            self.assertEqual(self.run_ds("verify", "10", str(self.wt)).returncode, 4)
        self.git(self.wt, "rm", "-q", "RED")
        self.git(self.wt, "commit", "-q", "-m", "Mend the gate")
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("red 3 times in a row", out.stderr)
        self.assertEqual(self.gate_runs(), 3)
        self.assertEqual(self.run_ds("start", "10", "11").returncode, 0)
        self.assertEqual(self.run_ds("verify", "10", str(self.wt)).returncode, 0)

    def test_a_green_starts_the_count_of_reds_afresh(self):
        for n in range(2):
            self.commit(self.wt, "RED", "", f"Break the gate {n}")
            self.assertEqual(self.run_ds("verify", "10", str(self.wt)).returncode, 4)
            self.git(self.wt, "rm", "-q", "RED")
            self.git(self.wt, "commit", "-q", "-m", f"Mend the gate {n}")
            self.assertEqual(self.run_ds("verify", "10", str(self.wt)).returncode, 0)
        for n in range(2):
            self.commit(self.wt, "RED", str(n), f"Break the gate again {n}")
            self.assertEqual(self.run_ds("verify", "10", str(self.wt)).returncode, 4)

    def test_uncommitted_changes_refused(self):
        (self.wt / "a.txt").write_text("changed")
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 2)
        self.assertIn("uncommitted changes (a.txt)", out.stderr)
        self.assertEqual(self.gate_runs(), 0)

    def test_untracked_files_are_verified_past_with_a_warning(self):
        (self.wt / "b.txt").write_text("b")
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, r"^green [0-9a-f]{12}\n$")
        self.assertIn("untracked", out.stderr)
        self.assertIn("b.txt", out.stderr)

    def test_pinned_gate_wins_over_config(self):
        self.assertEqual(self.run_ds("gate", "10").stdout.strip(), GATE)
        self.run_ds("gate", "10", "false")
        self.assertEqual(self.run_ds("gate", "10").stdout.strip(), "false")
        self.assertEqual(self.run_ds("verify", "10", str(self.wt)).returncode, 4)

    def test_no_gate_refused(self):
        (self.repo / ".claude" / "drive-spec.json").write_text("{}")
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 2)
        self.assertIn("no verify gate", out.stderr)

    def hanging_gate(self, minutes):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": 'sleep 60 & echo $! > "$FIX/sleep.pid"; wait', "verifyTimeoutMinutes": minutes}))

    def sleep_pid(self):
        f = self.tmp / "sleep.pid"
        for _ in range(100):
            if f.exists() and f.read_text().strip():
                return int(f.read_text())
            time.sleep(0.05)
        self.fail("the gate never started")

    def assertGone(self, pid):
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
            if state.strip().startswith("Z"):
                return
            time.sleep(0.05)
        self.fail(f"pid {pid} still runs")

    def test_overrunning_gate_is_stopped_whole_and_red(self):
        self.hanging_gate(0.02)
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 4)
        self.assertIn("timed out after 0.02 minutes", out.stdout)
        self.assertGone(self.sleep_pid())
        with open(self.tmp / "verify.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_killed_verify_takes_its_gate_with_it(self):
        self.hanging_gate(5)
        proc = subprocess.Popen([str(SCRIPT), "verify", "10", str(self.wt)], cwd=self.repo, env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pid = self.sleep_pid()
        proc.terminate()
        self.assertEqual(proc.wait(timeout=15), 128 + 15)
        self.assertGone(pid)
        self.assertFalse((self.repo / ".git" / "drive-spec" / "spec-10" / "verified").exists())

    def test_waiting_for_the_lock_names_its_holder(self):
        lock = open(self.tmp / "verify.lock", "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write("pid 1 verifying abc in /elsewhere\n")
        lock.flush()
        proc = subprocess.Popen([str(SCRIPT), "verify", "10", str(self.wt)], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, text=True)
        self.assertEqual(proc.stdout.readline(), "waiting for the verify lock, held by pid 1 verifying abc in /elsewhere\n")
        lock.close()
        with proc.stdout:
            self.assertRegex(proc.stdout.read(), r"^green ")
        self.assertEqual(proc.wait(timeout=15), 0)

    def test_a_gate_that_locks_runs_while_another_holds_the_lock_and_is_told_its_path(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": 'test "$DRIVE_SPEC_VERIFY_LOCK" = "$FIX/verify.lock"'}))
        (self.wt / ".claude").mkdir()
        (self.wt / ".claude" / "drive-spec.json").write_text(json.dumps({"gateLocks": True}))
        with open(self.tmp / "verify.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertRegex(out.stdout, r"^green ")

    def test_without_an_override_the_verify_lock_is_the_repos_own(self):
        del self.env["DRIVE_SPEC_VERIFY_LOCK"]
        (self.repo / ".git" / "drive-spec").mkdir(exist_ok=True)
        lock = open(self.repo / ".git" / "drive-spec" / "verify.lock", "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write("pid 1 verifying abc in /elsewhere\n")
        lock.flush()
        proc = subprocess.Popen([str(SCRIPT), "verify", "10", str(self.wt)], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, text=True)
        self.assertEqual(proc.stdout.readline(), "waiting for the verify lock, held by pid 1 verifying abc in /elsewhere\n")
        lock.close()
        with proc.stdout:
            self.assertRegex(proc.stdout.read(), r"^green ")
        self.assertEqual(proc.wait(timeout=15), 0)

    def test_without_an_override_a_gate_that_locks_is_told_the_host_wide_path(self):
        del self.env["DRIVE_SPEC_VERIFY_LOCK"]
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": 'test "$DRIVE_SPEC_VERIFY_LOCK" = /tmp/drive-spec-verify.lock'}))
        (self.wt / ".claude").mkdir()
        (self.wt / ".claude" / "drive-spec.json").write_text(json.dumps({"gateLocks": True}))
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertRegex(out.stdout, r"^green ")

    def test_gate_locks_in_the_main_checkout_alone_still_takes_the_lock(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "gateLocks": True}))
        lock = open(self.tmp / "verify.lock", "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.Popen([str(SCRIPT), "verify", "10", str(self.wt)], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, text=True)
        self.assertRegex(proc.stdout.readline(), r"^waiting for the verify lock")
        lock.close()
        with proc.stdout:
            self.assertRegex(proc.stdout.read(), r"^green ")
        self.assertEqual(proc.wait(timeout=15), 0)

    def hold(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": HELD_GATE}))

    def test_bounded_wait_returns_pending_and_the_gate_runs_on(self):
        self.hold()
        out = self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "0.001")
        self.assertEqual(out.returncode, 6, out.stderr)
        self.assertRegex(out.stdout, r"^running [0-9a-f]{12}: the gate is still running")
        wait_for_pid(self.tmp / "held.pid")
        (self.tmp / "go").write_text("")
        out = self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, r"green [0-9a-f]{12}")
        self.assertEqual(self.gate_runs(), 1)

    def test_a_bounded_wait_on_a_gate_queued_for_a_slot_says_who_holds_it(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": (
            'echo "waiting for one of 2 verify slots, held by pid 9 verifying x" >&2; ' + HELD_GATE)}))
        out = self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "0.01")
        self.assertEqual(out.returncode, 6, out.stderr)
        self.assertRegex(out.stdout, r"^running [0-9a-f]{12}: queued after 0\.01 minutes, waiting for one of 2 "
                                     r"verify slots, held by pid 9 verifying x; run this same command again")
        (self.tmp / "go").write_text("")
        self.assertEqual(self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "1").returncode, 0)

    def test_a_bounded_wait_on_the_verify_lock_says_who_holds_it(self):
        lock = open(self.tmp / "verify.lock", "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write("pid 1 verifying abc in /elsewhere\n")
        lock.flush()
        out = self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "0.01")
        self.assertEqual(out.returncode, 6, out.stderr)
        self.assertIn("queued after 0.01 minutes, waiting for the verify lock, held by pid 1 verifying abc", out.stdout)
        lock.close()
        self.assertEqual(self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "1").returncode, 0)

    def test_a_second_run_on_the_same_commit_attaches(self):
        self.hold()
        first = subprocess.Popen([str(SCRIPT), "verify", "10", str(self.wt)], cwd=self.repo, env=self.env,
                                 stdout=subprocess.PIPE, text=True)
        wait_for_pid(self.tmp / "held.pid")
        second = subprocess.Popen([str(SCRIPT), "verify", "10", str(self.wt)], cwd=self.repo, env=self.env,
                                  stdout=subprocess.PIPE, text=True)
        self.assertRegex(second.stdout.readline(), r"^attached to the gate already running on [0-9a-f]{12}")
        (self.tmp / "go").write_text("")
        for proc in (first, second):
            with proc.stdout:
                self.assertRegex(proc.stdout.read(), r"green [0-9a-f]{12}\n$")
            self.assertEqual(proc.wait(timeout=15), 0)
        self.assertEqual(self.gate_runs(), 1)

    def test_a_red_verdict_reaches_the_caller_that_attached(self):
        self.hold()
        self.commit(self.wt, "RED", "", "Break the gate")
        self.assertEqual(self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "0.001").returncode, 6)
        (self.tmp / "go").write_text("")
        out = self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "1")
        self.assertEqual(out.returncode, 4)
        self.assertIn("red ", out.stdout)

    def test_a_new_commit_waits_out_the_gate_on_the_old_one(self):
        self.hold()
        self.assertEqual(self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "0.001").returncode, 6)
        wait_for_pid(self.tmp / "held.pid")
        self.commit(self.wt, "b.txt", "b\n", "Add b")
        out = self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "0.001")
        self.assertEqual(out.returncode, 6)
        self.assertIn("waiting for the gate already running on", out.stdout)

    def test_cleanup_stops_a_detached_gate_and_removes_its_files(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": 'sleep 600 & echo $! > "$FIX/held.pid"; wait'}))
        self.assertEqual(self.run_ds("verify", "10", str(self.wt), "--wait-minutes", "0.001").returncode, 6)
        held = wait_for_pid(self.tmp / "held.pid")
        self.doCleanups()
        assert_gone(self, held)
        self.assertFalse(self.tmp.exists())

    def test_pr_head_verified_outside_a_spec_run(self):
        out = self.run_ds("verify", "pr-33", str(self.wt), "--gate", "true")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(any((self.repo / ".git" / "drive-spec" / "pr-33" / "verified").iterdir()))
        self.assertIn("(already verified)", self.run_ds("verify", "pr-33", str(self.wt), "--gate", "true").stdout)
        self.assertNotIn("(already verified)", self.run_ds("verify", "pr-33", str(self.wt), "--gate", "false").stdout)

    def test_only_the_pinned_gate_decides(self):
        (self.wt / "RED").write_text("x")
        self.git(self.wt, "add", "RED")
        self.git(self.wt, "commit", "-qm", "Break the gate")
        out = self.run_ds("verify", "10", str(self.wt), "--gate", "true")
        self.assertEqual(out.returncode, 2)
        self.assertIn("--gate goes with pr-<n> only", out.stderr)
        self.run_ds("gate", "10", "true")
        self.assertEqual(self.run_ds("verify", "10", str(self.wt)).returncode, 0)
        self.run_ds("gate", "10", GATE)
        out = self.run_ds("verify", "10", str(self.wt))
        self.assertEqual(out.returncode, 4, out.stdout)
        self.assertEqual(self.run_ds("integrate", "10", "11", "--report", NONE).returncode, 4)
        self.assertFalse(any(p["merged_at"] for p in self.gh_state()["pulls"]))


class Integrate(Cli):
    def test_takes_the_old_deviations_flag(self):
        out = self.run_ds("integrate", "10", "11", "--deviations", NONE)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_opens_pr_and_merges_at_the_verified_head(self):
        out = self.run_ds("integrate", "10", "11", "--report",
                          "Deviations:\n- none of note\nUnverified:\n- the toast shows only in a running app")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        pr = self.gh_state()["pulls"][0]
        self.assertEqual((pr["base"], pr["head"], pr["state"]),
                         ("agent/local-spec-10-export", "agent/issue-11-serializer", "closed"))
        self.assertEqual(pr["title"], "Create the serializer")
        head = self.origin_sha("agent/issue-11-serializer")
        self.assertEqual(re.sub(r" at \S+", " at T", pr["body"]),
                         f"Slice of #10. Ref #11.\n\nVerification:\n- Gate: `{GATE}`\n- Verdict: green {head[:12]} at T"
                         "\n\nUnverified:\n- the toast shows only in a running app\n\nDeviations:\n- none of note")
        self.git(self.wt, "fetch", "-q", "origin")
        self.assertEqual(self.git(self.wt, "show", "origin/agent/local-spec-10-export:a.txt"), "a")

    def test_a_run_proof_goes_in_every_slice_pr(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "runProof": "docs/run.md"}))
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("proved beyond the gate per `docs/run.md`", out.stderr)
        out = self.run_ds("integrate", "10", "11", "--report", NONE + "\nProof:\nran the export, saw the CSV")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("\n- Run proof (per `docs/run.md`): ran the export, saw the CSV\n",
                      self.gh_state()["pulls"][0]["body"])

    def test_refuses_a_gate_file_change_its_deviations_leave_out(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE + " && test -n gate.sh"}))
        self.commit(self.wt, "gate.sh", "true\n", "Loosen the gate")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("changes what judges it", out.stderr)
        self.assertIn("gate.sh (a gate file, changed)", out.stderr)
        self.assertEqual(self.gh_state()["pulls"], [])
        out = self.run_ds("integrate", "10", "11", "--report",
                          "Deviations:\n- gate.sh: the serializer needs its fixture built first\nUnverified: none")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def adr_on_base(self, text):
        (self.repo / "docs" / "adr").mkdir(parents=True, exist_ok=True)
        self.commit(self.repo, "docs/adr/0001-one-row.md", text, "Record ADR 0001")
        self.git(self.repo, "push", "-q", "origin", "main", "main:agent/local-spec-10-export")
        self.git(self.wt, "pull", "-q", "--no-rebase", "origin", "agent/local-spec-10-export")

    ADR = "# 0001 One row\n\n**Status**: Accepted\n\n## Context\n\nPhones.\n\n## Decision\n\nOne row.\n"

    def test_refuses_an_amended_base_adr_its_deviations_leave_out(self):
        self.adr_on_base(self.ADR)
        self.commit(self.wt, "docs/adr/0001-one-row.md", self.ADR.replace("One row.", "Two rows."), "Fold to two rows")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("amends ADRs base already has", out.stderr)
        self.assertIn("docs/adr/0001-one-row.md", out.stderr)
        self.assertIn("drive-spec ask 10", out.stderr)
        self.assertIn("--ref #11", out.stderr)
        self.assertEqual(self.gh_state()["pulls"], [])
        out = self.run_ds("integrate", "10", "11", "--report",
                          "Deviations:\n- docs/adr/0001-one-row.md: two rows, as the operator answered\nUnverified: none")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_an_adr_edit_outside_its_decision_and_an_adr_new_to_base_pass(self):
        self.adr_on_base(self.ADR)
        self.commit(self.wt, "docs/adr/0001-one-row.md", self.ADR.replace("Phones.", "Phones, at 375px."),
                    "Sharpen the context")
        self.commit(self.wt, "docs/adr/0002-new.md", self.ADR, "Record ADR 0002")
        self.commit(self.wt, "docs/adr/0002-new.md", self.ADR.replace("One row.", "Two rows."), "Amend ADR 0002")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_refuses_an_adr_under_configured_adr_paths(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "adrPaths": ["decisions/*"]}))
        (self.repo / "decisions").mkdir()
        self.commit(self.repo, "decisions/one.md", self.ADR, "Record a decision")
        self.git(self.repo, "push", "-q", "origin", "main", "main:agent/local-spec-10-export")
        self.git(self.wt, "pull", "-q", "--no-rebase", "origin", "agent/local-spec-10-export")
        self.commit(self.wt, "decisions/one.md", self.ADR + "\n**Amended**: 2026-12-11 — two rows\n", "Amend it")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("decisions/one.md", out.stderr)

    def test_refuses_a_deleted_test_its_deviations_leave_out(self):
        self.advance_spec("test_serializer.py", "x\n")
        self.git(self.wt, "pull", "-q", "--no-rebase", "origin", "agent/local-spec-10-export")
        self.git(self.wt, "rm", "-q", "test_serializer.py")
        self.git(self.wt, "commit", "-q", "-m", "Drop the serializer test")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("test_serializer.py (a test, deleted)", out.stderr)

    def test_skips_the_gate_on_an_already_verified_head(self):
        self.run_ds("verify", "10", str(self.wt))
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.gate_runs(), 1)

    def test_reverifies_after_merging_an_advanced_spec_branch(self):
        self.run_ds("verify", "10", str(self.wt))
        self.advance_spec("other.txt", "o\n")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.gate_runs(), 2)
        self.assertTrue((self.wt / "other.txt").exists())

    def test_red_after_merge_does_not_merge(self):
        self.run_ds("verify", "10", str(self.wt))
        self.advance_spec("RED", "")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 4)
        self.assertIn("halt the run", out.stdout)
        self.assertEqual(self.gh_state()["pulls"][0]["state"], "open")

    def test_conflict_exits_3_with_a_clean_worktree(self):
        self.advance_spec("a.txt", "theirs\n")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 3, out.stderr)
        self.assertIn("conflict merging agent/local-spec-10-export", out.stdout)
        self.assertIn("a.txt", out.stdout)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "")
        self.assertEqual(self.gh_state()["pulls"][0]["state"], "open")

    def test_conflict_resolved_by_a_merger_then_integrates(self):
        self.advance_spec("a.txt", "theirs\n")
        self.run_ds("integrate", "10", "11", "--report", NONE)
        self.git(self.wt, "fetch", "-q", "origin")
        subprocess.run(["git", "merge", "origin/agent/local-spec-10-export"], cwd=self.wt, env=self.env,
                       capture_output=True)
        (self.wt / "a.txt").write_text("both\n")
        self.git(self.wt, "commit", "-qam", "Merge the spec branch")
        out = self.run_ds("integrate", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_commit_with_a_body_refused(self):
        (self.wt / "b.txt").write_text("b")
        self.git(self.wt, "add", "b.txt")
        self.git(self.wt, "commit", "-q", "-m", "Add b", "-m", "Co-Authored-By: someone")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2)
        self.assertIn("Add b", out.stderr)
        self.assertEqual(self.gh_state()["pulls"], [])

    def test_new_pr_needs_a_report(self):
        out = self.run_ds("integrate", "10", "11")
        self.assertEqual(out.returncode, 2)
        self.assertIn("--report", out.stderr)

    def test_report_needs_both_lists(self):
        out = self.run_ds("integrate", "10", "11", "--report", "Deviations: none")
        self.assertEqual(out.returncode, 2)
        self.assertIn("no Unverified:", out.stderr)
        self.assertEqual(self.gh_state()["pulls"], [])

    def test_report_from_stdin(self):
        out = subprocess.run([str(SCRIPT), "integrate", "10", "11", "--report", "-"], cwd=self.repo,
                             input="Deviations:\n- built as a modal\nUnverified: none\n", capture_output=True,
                             text=True, env=self.env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.gh_state()["pulls"][0]["body"].endswith(
            "Unverified: none\n\nDeviations:\n- built as a modal"))

    def test_local_only_slice_needs_its_proof(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": GATE, "localOnly": {"label": "needs:desktop", "proof": "docs/proof.md"}}))
        self.edit_state(lambda st: st["issues"]["11"]["labels"].append("needs:desktop"))
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2)
        self.assertIn("Proof:", out.stderr)
        out = self.run_ds("integrate", "10", "11", "--report", NONE + "\nProof: exported from the desktop app")
        self.assertEqual(out.returncode, 0, out.stderr)
        body = self.gh_state()["pulls"][0]["body"]
        self.assertRegex(body, r"- Verdict: green \w{12} at \S+\n- Local proof \(`needs:desktop`, per "
                               r"`docs/proof.md`\): exported from the desktop app\n\nUnverified: none")

    def test_one_integration_at_a_time(self):
        notes = self.repo / ".git" / "drive-spec" / "spec-10"
        notes.mkdir(parents=True, exist_ok=True)
        with open(notes / "integrate.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2)
        self.assertIn("one slice at a time", out.stderr)

    def test_dirty_worktree_refused(self):
        (self.wt / "a.txt").write_text("changed")
        self.assertEqual(self.run_ds("integrate", "10", "11", "--report", NONE).returncode, 2)

    def test_untracked_files_refused(self):
        (self.wt / "b.txt").write_text("b")
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 2)
        self.assertIn("uncommitted changes", out.stderr)


class IntegratePending(Cli):
    def test_resumes_where_the_bounded_wait_stopped(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": HELD_GATE}))
        out = self.run_ds("integrate", "10", "11", "--report", NONE, "--wait-minutes", "0.001")
        self.assertEqual(out.returncode, 6, out.stdout + out.stderr)
        self.assertIn("integrate 10 11` again", out.stdout)
        wait_for_pid(self.tmp / "held.pid")
        (self.tmp / "go").write_text("")
        out = self.run_ds("integrate", "10", "11", "--wait-minutes", "1")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("merged #100", out.stdout)
        self.assertEqual(self.gate_runs(), 1)


class Land(Cli):
    def integrate(self):
        out = self.run_ds("integrate", "10", "11", "--report", NONE)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_lands_a_merged_slice(self):
        self.integrate()
        out = self.run_ds("land", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("landed #11 via #100; landed 1/2", out.stdout)
        st = self.gh_state()
        self.assertEqual(st["issues"]["11"]["state"], "closed")
        self.assertEqual(st["issues"]["11"]["labels"], [])
        comments = {c["issue"]: c["body"] for c in st["comments"]}
        self.assertEqual(comments[11], "Landed in #100 on `agent/local-spec-10-export`.")
        self.assertIn("- [x] #11 Create the serializer\n- [ ] #12 Wire the route\n\nSpec PR: #101", comments[10])
        spec_pr = st["pulls"][1]
        self.assertEqual((spec_pr["base"], spec_pr["head"], spec_pr["draft"]), ("main", "agent/local-spec-10-export", True))
        self.assertTrue(spec_pr["body"].startswith("Ref #10\n"))
        self.assertFalse(self.wt.exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", "agent/issue-11-*"), "")
        self.assertEqual(self.git(self.repo, "ls-remote", "--heads", "origin", "agent/issue-11-*"), "")
        self.assertEqual(self.git(self.spec_wt, "rev-parse", "HEAD"), self.origin_sha("agent/local-spec-10-export"))
        status = json.loads((self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").read_text())
        self.assertEqual((status["step"], status["state"], status["summary"]), ("build", "running", "landed 1/2"))
        self.assertEqual(status["pr_url"], "https://github.com/acme/app/pull/101")

    def test_rerun_is_idempotent(self):
        self.integrate()
        self.run_ds("land", "10", "11")
        out = self.run_ds("land", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        st = self.gh_state()
        self.assertEqual(len(st["pulls"]), 2)
        self.assertEqual(sorted(c["issue"] for c in st["comments"]), [10, 11])

    def test_second_landing_reuses_the_spec_pr_and_marks_building(self):
        self.integrate()
        self.run_ds("land", "10", "11")
        self.state = self.gh_state()
        self.state["issues"]["12"]["labels"] = ["agent:in-progress"]
        self.save()
        out = self.run_ds("progress", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        st = self.gh_state()
        self.assertEqual(len(st["pulls"]), 2)
        progress = [c["body"] for c in st["comments"] if c["issue"] == 10]
        self.assertEqual(len(progress), 1)
        self.assertIn("- [ ] #12 Wire the route ← building", progress[0])

    def test_unmerged_slice_refused(self):
        out = self.run_ds("land", "10", "11")
        self.assertEqual(out.returncode, 2)
        self.assertIn("integrate it first", out.stderr)
        self.assertTrue(self.wt.exists())

    def test_not_a_slice_refused(self):
        self.assertEqual(self.run_ds("land", "10", "99").returncode, 2)


def slices(*specs):
    """Plan slices from (number, state, blockers, labels[, waiting_on]) tuples, already in build order."""
    return {"slices": [{"number": n, "title": f"Slice {n}", "state": st, "blockers": list(b), "labels": list(l),
                        "waiting_on": list(rest[0]) if rest else [],
                        "branch": f"agent/issue-{n}-x" if st in ("in-flight", "open-pr") else None,
                        "pr": 40 + n if st == "open-pr" else None} for n, st, b, l, *rest in specs]}


def picked(f):
    return [(p["number"], p["action"]) for p in f["picks"]]


class Pick(unittest.TestCase):
    def test_parallel_takes_the_whole_frontier_with_actions(self):
        f = ds.pick(slices((11, "closed", [], []), (12, "todo", [11], []), (13, "in-flight", [11], []),
                           (14, "open-pr", [], []), (15, "todo", [12], [])))
        self.assertEqual(picked(f), [(12, "build"), (13, "continue"), (14, "integrate")])
        self.assertIsNone(f["stop"])

    def test_sequential_takes_the_lowest_and_waits_while_one_runs(self):
        plan = slices((12, "todo", [], []), (11, "todo", [], []))
        self.assertEqual(picked(ds.pick(plan, parallel=False)), [(11, "build")])
        f = ds.pick(plan, running=[11], parallel=False)
        self.assertEqual((picked(f), f["running"], f["stop"]), ([], [11], None))
        self.assertIn("wait:", ds.render_picks(f))

    def test_running_slices_are_not_picked_again(self):
        f = ds.pick(slices((11, "todo", [], []), (12, "todo", [], [])), running=[11, 99])
        self.assertEqual((picked(f), f["running"]), ([(12, "build")], [11]))

    def test_local_only_slices_never_build_beside_each_other(self):
        plan = slices((11, "todo", [], ["needs:desktop"]), (12, "todo", [], ["needs:desktop"]), (13, "todo", [], []))
        self.assertEqual(picked(ds.pick(plan, local_label="needs:desktop")), [(11, "build"), (13, "build")])
        f = ds.pick(plan, running=[11], local_label="needs:desktop")
        self.assertEqual(picked(f), [(13, "build")])

    def test_ceiling_limits_picks_then_stops(self):
        plan = slices((11, "todo", [], []), (12, "todo", [], []), (13, "todo", [], []))
        self.assertEqual(picked(ds.pick(plan, max_slices=3, landed=1)), [(11, "build"), (12, "build")])
        self.assertEqual(picked(ds.pick(plan, running=[11], max_slices=2, landed=1)), [])
        f = ds.pick(plan, max_slices=2, landed=2)
        self.assertEqual(f["stop"], "ceiling")
        self.assertIn("stop: ceiling, 2 landed this run", ds.render_picks(f))

    def test_cap_limits_how_many_run_at_once(self):
        plan = slices((11, "todo", [], []), (12, "todo", [], []), (13, "todo", [], []))
        self.assertEqual(picked(ds.pick(plan, cap=2)), [(11, "build"), (12, "build")])
        self.assertEqual(picked(ds.pick(plan, running=[11], cap=2)), [(12, "build")])
        f = ds.pick(plan, running=[11, 12], cap=2)
        self.assertEqual((picked(f), f["stop"]), ([], None))
        self.assertEqual(picked(ds.pick(plan, running=[11], cap=3, max_slices=2, landed=0)), [(12, "build")])

    def test_only_held_and_what_they_block_stops(self):
        f = ds.pick(slices((11, "closed", [], []), (12, "held", [11], []), (13, "todo", [12], [])))
        self.assertEqual((f["stop"], f["held"]), ("held", [12]))
        self.assertIn("stop: held, only held slices and those they block remain: #12", ds.render_picks(f))

    def test_a_waiting_slice_is_not_picked(self):
        f = ds.pick(slices((11, "waiting", [], [], [3]), (12, "todo", [], [])))
        self.assertEqual((picked(f), f["stop"]), ([(12, "build")], None))

    def test_only_what_waits_outside_the_spec_stops_naming_the_blockers(self):
        plan = slices((11, "closed", [], []), (12, "waiting", [11], [], [3, 5]), (13, "todo", [12], []),
                      (14, "waiting", [], [], [3]))
        f = ds.pick(plan)
        self.assertEqual((f["stop"], f["waiting"]), ("waiting", {"3": [12, 14], "5": [12]}))
        self.assertEqual(ds.render_picks(f),
                         "stop: waiting, what is left waits on issues outside the spec: #3 (for #12, #14), #5 (for #12)")

    def test_waiting_stops_nothing_while_a_slice_runs_and_yields_to_the_ceiling(self):
        plan = slices((11, "todo", [], []), (12, "waiting", [], [], [3]))
        self.assertEqual(ds.pick(plan, running=[11])["stop"], None)
        self.assertEqual(ds.pick(slices((11, "closed", [], []), (12, "waiting", [], [], [3])), max_slices=1,
                                 landed=1)["stop"], "ceiling")

    def test_waiting_wins_over_held(self):
        f = ds.pick(slices((11, "held", [], []), (12, "waiting", [], [], [3])))
        self.assertEqual(f["stop"], "waiting")

    def test_done_and_blocked(self):
        self.assertEqual(ds.pick(slices((11, "closed", [], [])))["stop"], "done")
        f = ds.pick(slices((11, "todo", [], ["agent:blocked"])))
        self.assertEqual((f["stop"], f["blocked"]), ("blocked", [11]))


class Mode(unittest.TestCase):
    def mode(self, config, cloud, sequential=False):
        return ds.Run.mode(types.SimpleNamespace(config=config, cloud=cloud), sequential, None)

    def test_cloud_caps_parallel_slices_at_two_by_default(self):
        self.assertEqual(self.mode({}, True), (True, None, 2))
        self.assertEqual(self.mode({"cloudMaxParallel": 4}, True), (True, None, 4))

    def test_local_caps_parallel_slices_at_three_by_default(self):
        self.assertEqual(self.mode({}, False), (True, None, 3))
        self.assertEqual(self.mode({"localMaxParallel": 5}, False), (True, None, 5))

    def test_each_place_reads_only_its_own_cap(self):
        self.assertEqual(self.mode({"cloudMaxParallel": 4}, False), (True, None, 3))
        self.assertEqual(self.mode({"localMaxParallel": 5}, True), (True, None, 2))

    def test_no_cap_when_sequential(self):
        self.assertEqual(self.mode({}, True, sequential=True), (False, None, None))
        self.assertEqual(self.mode({}, False, sequential=True), (False, None, None))

    def test_a_frontier_of_five_starts_three_locally_and_two_in_the_cloud(self):
        five = slices(*((n, "todo", [], []) for n in range(11, 16)))
        for config, cloud, started in (({}, False, [11, 12, 13]), ({"localMaxParallel": 4}, False, [11, 12, 13, 14]),
                                       ({"localMaxParallel": 4}, True, [11, 12])):
            parallel, max_slices, cap = self.mode(config, cloud)
            f = ds.pick(five, parallel=parallel, max_slices=max_slices, cap=cap)
            self.assertEqual(picked(f), [(n, "build") for n in started])

    def test_a_cap_that_is_not_a_whole_number_of_at_least_one_refuses(self):
        for key, cloud in (("cloudMaxParallel", True), ("localMaxParallel", False)):
            for bad in (0, "2", True, 1.5):
                with self.assertRaises(ds.Failed) as e:
                    self.mode({key: bad}, cloud)
                self.assertEqual(e.exception.code, ds.REFUSE)
                self.assertIn(key, str(e.exception))


class Brief(unittest.TestCase):
    def run_(self, config):
        return types.SimpleNamespace(config=config, repo="acme/app", spec=10, notes=Path("/n"))

    def test_fills_every_placeholder(self):
        b = ds.brief(self.run_({"localOnly": {"label": "needs:desktop", "proof": "docs/proof.md"}}),
                     12, Path("/w/issue-12"), "main", True, True)
        self.assertNotRegex(b, r"<(?!report>)[a-z][a-z ]*>|<If ")
        for part in ["Worktree: /w/issue-12.", "gh api repos/acme/app/issues/12", "Spec: #10",
                     "git log --oneline origin/main..HEAD", "/n/issue-12.md", "drive-spec verify 10 /w/issue-12",
                     "carry on.", "carries `needs:desktop`", "`docs/proof.md`", "`proof` is one line"]:
            self.assertIn(part, b)

    def test_drops_conditions_that_do_not_hold(self):
        b = ds.brief(self.run_({}), 12, Path("/w/issue-12"), "main", False, False)
        self.assertNotIn("carry on", b)
        self.assertNotIn("prove it", b)
        self.assertIn("`proof` is `null`.", b)
        self.assertIn("before you report, `git status --short` must print nothing", b)
        self.assertNotRegex(b, r"<(?!report>)[a-z][a-z ]*>|<If ")

    def test_a_tracker_key_is_named_for_citing(self):
        b = ds.brief(self.run_({}), 12, Path("/w/issue-12"), "main", False, False, "FOL-1936")
        self.assertIn("The spec's tracker key is FOL-1936: a changelog entry or ADR that cites this work cites FOL-1936", b)
        self.assertNotIn("tracker key", ds.brief(self.run_({}), 12, Path("/w/issue-12"), "main", False, False))

    def test_merger_brief_fills_every_placeholder(self):
        b = ds.merger_brief(self.run_({}), 12, Path("/w/issue-12"), "git merge abc123", ["a.txt", "b.txt"])
        self.assertNotRegex(b, r"<[a-z][a-z ]*>|<If ")
        for part in ["Worktree: /w/issue-12,", "gh api repos/acme/app/issues/12", "spec #10",
                     "`git merge abc123`", "conflicted in: a.txt, b.txt", "drive-spec verify 10 /w/issue-12"]:
            self.assertIn(part, b)


class Frontier(Cli):
    def test_text(self):
        out = self.run_ds("frontier", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "build #11 Create the serializer\n")

    def test_inbox_comes_first(self):
        status = self.repo / ".git" / "drive-spec" / "status"
        status.mkdir(parents=True)
        (status / "spec-10.inbox.md").write_text("## main advanced: #5\nOverlaps your branch: none\n")
        out = self.run_ds("frontier", "10")
        self.assertEqual(out.returncode, 5)
        self.assertIn("## main advanced: #5", out.stdout)
        self.assertEqual(self.run_ds("frontier", "10").returncode, 0)

    def test_integrate_checks_the_inbox_too(self):
        status = self.repo / ".git" / "drive-spec" / "status"
        status.mkdir(parents=True)
        (status / "spec-10.inbox.md").write_text("## main advanced: #5\n")
        self.assertEqual(self.run_ds("integrate", "10", "11", "--report", NONE).returncode, 5)
        self.assertEqual(self.gh_state()["pulls"], [])

    def test_blocked_slice_refuses(self):
        self.edit_state(lambda st: st["issues"]["11"]["labels"].append("agent:blocked"))
        out = self.run_ds("frontier", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("#11 carries agent:blocked", out.stderr)
        self.assertIn("drive-spec unblock 10 11", out.stderr)
        self.assertIn("is not blocked", self.run_ds("unblock", "10", "12").stderr)
        self.assertIn("is not a slice of #10", self.run_ds("unblock", "10", "99").stderr)
        out = self.run_ds("unblock", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("agent:blocked", self.gh_state()["issues"]["11"]["labels"])
        self.assertEqual(self.run_ds("frontier", "10").returncode, 0)

    def test_ceiling_counts_landings_since_the_gate_was_pinned(self):
        out = self.run_ds("frontier", "10", "--max", "1")
        self.assertEqual(out.returncode, 2)
        self.assertIn("pin the gate", out.stderr)
        self.run_ds("gate", "10", GATE)
        self.land_11()
        self.assertEqual(self.run_ds("frontier", "10", "--max", "1").stdout, "stop: ceiling, 1 landed this run\n")
        self.run_ds("gate", "10", GATE)
        self.assertEqual(self.run_ds("frontier", "10", "--max", "1").stdout, "build #12 Wire the route\n")


class SyncBase(Cli):
    def test_merges_base_into_the_spec_branch_and_pushes(self):
        self.run_ds("gate", "10", GATE)
        work = self.tmp / "base-fix"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, "fix.txt", "fixed\n", "Fix the flaky factory")
        self.git(work, "push", "-q", "origin", "main")
        out = self.run_ds("sync-base", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("merged origin/main into agent/local-spec-10-export and pushed", out.stdout)
        self.assertEqual(self.git(self.repo, "show", "origin/agent/local-spec-10-export:fix.txt"), "fixed")
        self.assertIn("already holds origin/main", self.run_ds("sync-base", "10").stdout)

    def test_a_conflict_is_aborted_and_named(self):
        self.run_ds("gate", "10", GATE)
        self.commit(self.spec_wt, "fix.txt", "mine\n", "Add fix.txt")
        self.git(self.spec_wt, "push", "-q", "origin", "HEAD:agent/local-spec-10-export")
        work = self.tmp / "base-fix"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, "fix.txt", "theirs\n", "Add fix.txt on main")
        self.git(work, "push", "-q", "origin", "main")
        out = self.run_ds("sync-base", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("conflicts with agent/local-spec-10-export in fix.txt", out.stderr)
        self.assertEqual(self.git(self.spec_wt, "status", "--porcelain"), "")


class Outside(Cli):
    """A slice blocked by an issue outside the spec waits for it, then starts from a spec branch holding base."""

    def setUp(self):
        super().setUp()
        self.state["issues"]["5"] = self.issue(5, "Fix the factory", "## What\n\nA fix.\n")
        self.state["issues"]["12"]["body"] = "## Parent\n\n#10\n\n## Blocked by\n\n- #11\n- #5\n"
        self.save()

    def advance_base(self, text="fixed\n"):
        work = self.tmp / "base-fix"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, "fix.txt", text, "Fix the factory")
        self.git(work, "push", "-q", "origin", "main")

    def close_5(self):
        self.edit_state(lambda st: st["issues"]["5"].update(state="closed"))

    def test_plan_shows_the_waiting_slices_and_reads_native_dependencies(self):
        self.edit_state(lambda st: st.update(deps={"11": [6]}) or st["issues"].update(
            {"6": self.issue(6, "Bump the SDK", "## What\n\nBump.\n")}))
        out = self.run_ds("plan", "10", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        p = json.loads(out.stdout)
        self.assertEqual([(s["number"], s["state"], s["waiting_on"]) for s in p["slices"]],
                         [(11, "waiting", [6]), (12, "waiting", [5])])
        self.assertIn("outside the spec: #6 open (for #11), #5 open (for #12)", self.run_ds("plan", "10").stdout)

    def test_plan_reads_repo_qualified_blockers_as_a_linear_mirror_writes_them(self):
        slug = ds.repo_slug(str(self.origin))
        self.state["issues"]["12"]["body"] = (f"## Parent\n\n{slug}#10\n\n## Blocked by\n\n"
                                              f"* {slug}#11 (native blocked-by link set).\n* {slug}#5\n* other/lib#6\n")
        self.save()
        p = json.loads(self.run_ds("plan", "10", "--json").stdout)
        self.assertEqual([(s["number"], s["blockers"], s["external_blockers"], s["state"]) for s in p["slices"]],
                         [(11, [], [], "todo"), (12, [11], [5], "waiting")])
        self.close_5()
        p = json.loads(self.run_ds("plan", "10", "--json").stdout)
        self.assertEqual(p["slices"][1]["state"], "todo")

    def test_frontier_stops_on_waiting_and_start_refuses_the_waiting_slice(self):
        self.land_11()
        out = self.run_ds("frontier", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout,
                         "stop: waiting, what is left waits on issues outside the spec: #5 (for #12)\n")
        out = self.run_ds("start", "10", "12")
        self.assertEqual(out.returncode, 2)
        self.assertIn("#12 is not on the frontier: it waits on #5, outside the spec", out.stderr)

    def test_start_takes_base_in_once_the_outside_blocker_closed(self):
        self.land_11()
        self.advance_base()
        self.close_5()
        out = self.run_ds("start", "10", "12")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("merged origin/main into agent/local-spec-10-export and pushed", out.stdout)
        self.assertEqual(self.git(self.repo, "show", "origin/agent/local-spec-10-export:fix.txt"), "fixed")
        self.assertEqual((self.repo / ".claude" / "worktrees" / "issue-12" / "fix.txt").read_text(), "fixed\n")

    def test_a_slice_with_no_outside_blocker_starts_without_base(self):
        self.edit_state(lambda st: st["issues"]["12"].update(body="## Parent\n\n#10\n\n## Blocked by\n\n#11\n"))
        self.land_11()
        self.advance_base()
        out = self.run_ds("start", "10", "12")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("merged origin/main", out.stdout)
        self.assertFalse((self.repo / ".claude" / "worktrees" / "issue-12" / "fix.txt").exists())

    def test_a_base_that_conflicts_refuses_naming_sync_base(self):
        self.land_11()
        self.git(self.spec_wt, "pull", "-q", "origin", "agent/local-spec-10-export")
        self.commit(self.spec_wt, "fix.txt", "mine\n", "Add fix.txt")
        self.git(self.spec_wt, "push", "-q", "origin", "HEAD:agent/local-spec-10-export")
        self.advance_base("theirs\n")
        self.close_5()
        out = self.run_ds("start", "10", "12")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("conflicts with agent/local-spec-10-export in fix.txt", out.stderr)
        self.assertIn("then `drive-spec sync-base 10`", out.stderr)
        self.assertFalse((self.repo / ".claude" / "worktrees" / "issue-12").exists())

    def test_finish_waiting_needs_a_waiting_slice(self):
        self.close_5()
        self.assertEqual(self.run_ds("finish", "10", "waiting").returncode, 2)


class Defer(Cli):
    def test_takes_the_slice_out_of_the_run(self):
        out = self.run_ds("defer", "10", "12", "--why", "ships after #10 merges")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "deferred #12\n")
        self.assertIn("agent:deferred", self.gh_state()["issues"]["12"]["labels"])
        self.assertIn("ships after #10 merges", self.comments(12)[0])
        self.assertNotIn("#12", self.run_ds("frontier", "10").stdout)

    def test_refuses_a_slice_being_built(self):
        out = self.run_ds("defer", "10", "11", "--why", "later")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("#11 is building", out.stderr)

    def test_refuses_a_slice_another_one_waits_on(self):
        self.state["issues"]["11"]["labels"] = []
        self.save()
        out = self.run_ds("defer", "10", "11", "--why", "later")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("#12 (blocked by #11) would build without what blocks it", out.stderr)
        self.assertEqual(self.run_ds("defer", "10", "11", "12", "--why", "later").returncode, 0)


class Start(Cli):
    def test_fresh_slice_from_the_spec_head(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(
            json.dumps({"verify": GATE, "bootstrap": 'echo boot >> "$COUNTER.boot"'}))
        self.land_11()
        out = self.run_ds("start", "10", "12")
        self.assertEqual(out.returncode, 0, out.stderr)
        wt = self.repo / ".claude" / "worktrees" / "issue-12"
        self.assertIn(f"worktree {wt} on agent/issue-12-wire-the-route\n", out.stdout)
        brief = (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-12.md").read_text()
        self.assertIn(f"brief: {self.repo / '.git' / 'drive-spec' / 'spec-10' / 'brief-12.md'}\n", out.stdout)
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), self.origin_sha("agent/local-spec-10-export"))
        self.assertTrue((wt / "a.txt").exists())
        self.assertTrue(Path(f"{self.counter}.boot").exists())
        self.assertIn(f"drive-spec verify 10 {wt}", brief)
        self.assertNotIn("carry on", brief)
        self.assertIn("agent:in-progress", self.gh_state()["issues"]["12"]["labels"])
        self.assertEqual(self.status_file()["next"], "implementer builds #12")

    def test_not_on_the_frontier_refused(self):
        out = self.run_ds("start", "10", "12")
        self.assertEqual(out.returncode, 2)
        self.assertIn("blocked by #11", out.stderr)

    def test_existing_worktree_continues(self):
        out = self.run_ds("start", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("carry on", (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text())
        self.assertEqual(self.gh_state()["issues"]["11"]["labels"], ["agent:in-progress"])

    def test_reused_worktree_merges_what_landed_on_the_spec_branch(self):
        head = self.git(self.wt, "rev-parse", "HEAD")
        self.advance_spec("fix.txt", "fix\n")
        out = self.run_ds("start", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("merged origin/agent/local-spec-10-export into", out.stdout)
        self.assertEqual((self.wt / "fix.txt").read_text(), "fix\n")
        self.git(self.wt, "merge-base", "--is-ancestor", head, "HEAD")

    def test_reused_worktree_that_conflicts_with_the_spec_branch_leaves_it_to_integrate(self):
        self.commit(self.wt, "fix.txt", "mine\n", "Add fix.txt")
        head = self.git(self.wt, "rev-parse", "HEAD")
        self.advance_spec("fix.txt", "theirs\n")
        out = self.run_ds("start", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("it conflicts, so `integrate` merges it", out.stdout)
        self.assertEqual((self.git(self.wt, "rev-parse", "HEAD"), self.git(self.wt, "status", "--porcelain")), (head, ""))

    def test_local_branch_without_worktree_keeps_its_commits(self):
        head = self.git(self.wt, "rev-parse", "HEAD")
        self.git(self.repo, "worktree", "remove", str(self.wt))
        out = self.run_ds("start", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), head)

    def test_branch_on_origin_is_restored(self):
        self.git(self.wt, "push", "-q", "origin", "agent/issue-11-serializer")
        head = self.git(self.wt, "rev-parse", "HEAD")
        self.git(self.repo, "worktree", "remove", str(self.wt))
        self.git(self.repo, "branch", "-D", "agent/issue-11-serializer")
        out = self.run_ds("start", "10", "11")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), head)


FAKE_AGENT = r"""
import json, os, re, subprocess, sys, time

fix, wt = os.environ["FIX"], os.getcwd()
m = re.fullmatch(r"issue-(\d+)", os.path.basename(wt)).group(1)
proof = "proved it on the desktop" if os.path.exists(os.path.join(fix, f"proof-{m}")) else None
mode_file = os.path.join(fix, f"mode-{m}")
mode = open(mode_file).read().strip() if os.path.exists(mode_file) else "green"


def head():
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def verify():
    return subprocess.run([os.environ["DRIVE_SPEC"], "verify", "10", wt, "--wait-minutes", "9"], capture_output=True,
                          text=True).stdout.strip().splitlines()[-1]


def commit(name, *message):
    with open(name, "w") as f:
        f.write(f"{m} {os.getpid()}\n")
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-q", *[x for msg in message for x in ("-m", msg)]], check=True)


def result(session, text):
    print(json.dumps({"type": "result", "subtype": "success", "session_id": session, "result": text}), flush=True)


def limited(session):
    secs = open(os.path.join(fix, f"limit-{m}")).read().strip() if os.path.exists(os.path.join(fix, f"limit-{m}")) \
        else "0"
    line = "You've hit your 5-hour limit · resets 1:50pm (Atlantic/Madeira)"
    info = {"status": "rejected", "resetsAt": int(time.time() + float(secs)), "rateLimitType": "five_hour"}
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": info, "session_id": session}), flush=True)
    print(json.dumps({"type": "assistant", "error": "rate_limit", "is_api_error_message": True, "api_error_status": 429,
                      "message": {"content": [{"type": "text", "text": line}]}, "session_id": session}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
                      "api_error": "usage_limit_reached", "session_id": session, "result": line}), flush=True)
    sys.exit(0)


def block(sha, verdict, line, deviations=()):
    return "<report>" + json.dumps({"sha": sha, "verdict": verdict, "verdictLine": line, "deviations": list(deviations),
                                    "unverified": [], "proof": proof}) + "</report>"


if "brief-merge-" in sys.argv[-1]:
    with open(os.path.join(fix, f"merges-{m}"), "a") as f:
        f.write(f"{os.getpid()}\n")
    print(json.dumps({"type": "system", "subtype": "init", "session_id": f"sess-merge-{m}"}), flush=True)
    while os.path.exists(os.path.join(fix, f"hold-merge-{m}")) and not os.path.exists(os.path.join(fix, "go")):
        time.sleep(0.05)
    brief = open(re.fullmatch(r"Read (.*) and follow it\.", sys.argv[-1]).group(1)).read()
    merge = re.search(r"`(git merge [0-9a-f]{40})`", brief).group(1)
    how = open(os.path.join(fix, f"merger-{m}")).read().strip() if os.path.exists(os.path.join(fix, f"merger-{m}")) \
        else "resolve"
    subprocess.run(merge.split(), capture_output=True)
    if how == "leave":
        result(f"sess-merge-{m}", "I could not resolve a.txt.")
        sys.exit(0)
    with open("a.txt", "w") as f:
        f.write("both\n")
    subprocess.run(["git", "commit", "-q", "--no-edit", "-a"], check=True)
    if how == "again":
        other = os.path.join(fix, f"again-{m}")
        subprocess.run(["git", "clone", "-q", "-b", "agent/local-spec-10-export",
                        json.load(open(os.path.join(fix, "gh.json")))["origin"], other], check=True)
        with open(os.path.join(other, "a.txt"), "w") as f:
            f.write("again\n")
        subprocess.run(["git", "-C", other, "commit", "-qam", "Change a.txt again"], check=True)
        subprocess.run(["git", "-C", other, "push", "-q", "origin", "agent/local-spec-10-export"], check=True)
    result(f"sess-merge-{m}", "Merged it.")
    sys.exit(0)
if "--resume" in sys.argv:
    session = sys.argv[sys.argv.index("--resume") + 1]
    with open(os.path.join(fix, f"resumes-{m}"), "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    print(json.dumps({"type": "system", "subtype": "init", "session_id": session}), flush=True)
    if mode == "limit-always":
        limited(session)
    if mode == "limit-once":
        commit(f"work-{m}.txt", f"Build #{m}")
        result(session, block(head(), "green", verify()))
    elif mode == "undeclared":
        result(session, block(head(), "green", verify(), ["test_old.py: superseded by work-11.txt"]))
    elif mode == "dirty":
        subprocess.run(["git", "checkout", "--", "."], check=True)
        os.remove("rewritten.txt")
        result(session, block(head(), "green", verify()))
    elif mode == "dirty-stays":
        result(session, block(head(), "green", f"green {head()[:12]} (already verified)"))
    elif mode == "none-then-dirty":
        line = verify()
        open("rewritten.txt", "w").close()
        result(session, block(head(), "green", line))
    elif mode == "proof":
        proof = "ran the export, saw the CSV"
        result(session, block(head(), "green", f"green {head()[:12]} (already verified)"))
    elif mode == "proof-never":
        result(session, block(head(), "green", f"green {head()[:12]} (already verified)"))
    else:
        result(session, block(head(), "green", verify()) if mode == "malformed" else "I have nothing more to add.")
    sys.exit(0)
with open(os.path.join(fix, f"agent-{m}.json"), "w") as f:
    json.dump({"argv": sys.argv[1:], "stdin": sys.stdin.read(), "detached": os.getsid(0) == os.getpid(),
               "env": sorted(os.environ)}, f)
with open(os.path.join(fix, f"spawns-{m}"), "a") as f:
    f.write(f"{os.getpid()}\n")
print(json.dumps({"type": "system", "subtype": "init", "session_id": f"sess-{m}"}), flush=True)
while os.path.exists(os.path.join(fix, f"hold-{m}")) and not any(
        os.path.exists(os.path.join(fix, go)) for go in ("go", f"go-{m}")):
    time.sleep(0.05)
if mode.startswith("limit"):
    limited(f"sess-{m}")
die = os.path.join(fix, f"die-{m}")
if os.path.exists(die):
    left = int(open(die).read().strip() or 1) - 1
    if left:
        open(die, "w").write(str(left))
    else:
        os.remove(die)
    commit(f"partial-{m}.txt", f"Start #{m}")
    sys.exit(1)
if mode == "red-ungated":
    result(f"sess-{m}", f"I could not get the gate to run.\n\n{block(head(), 'red', 'red: the gate would not start')}")
    sys.exit(0)
if mode == "red":
    open("RED", "w").close()
if mode == "undeclared":
    subprocess.run(["git", "rm", "-q", "test_old.py"], check=True)
with open(f"work-{m}.txt", "w") as f:
    f.write(m + "\n")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-q", "-m", f"Build #{m}", *(["-m", "Co-Authored-By: someone"] if mode == "bodied" else [])],
               check=True)
line = verify()
sha = head()
if mode in ("behind", "unverified"):
    commit(f"late-{m}.txt", f"Tidy #{m}")
    if mode == "unverified":
        sha = head()
if mode.startswith("dirty"):
    with open(f"work-{m}.txt", "a") as f:
        f.write("rewritten by the run\n")
    open("rewritten.txt", "w").close()
if mode != "green" and mode != "bodied":
    verdict = "red" if mode == "red" else "green"
    text = {"none": "Built it.", "none-then-dirty": "Built it.", "malformed": "Built it.\n\n<report>{not json}</report>"}.get(mode)
    result(f"sess-{m}", text or f"Built it.\n\n{block(sha, verdict, line)}")
    sys.exit(0)
report = {"sha": sha, "verdict": "green", "verdictLine": line, "deviations": [f"kept the old flag for #{m}"],
          "unverified": [f"the toast for #{m} shows only in a running app", "the second line"], "proof": proof}
print(json.dumps({"type": "result", "subtype": "success", "session_id": f"sess-{m}",
                  "result": f"Built #{m}.\n\n<report>{json.dumps(report)}</report>"}), flush=True)
"""


class BuildCase(Cli):
    """`Cli` with the fake agent on the PATH as `claude`."""

    def setUp(self):
        super().setUp()
        agent = self.tmp / "bin" / "claude"
        agent.write_text(f"#!{sys.executable}\n{FAKE_AGENT}")
        agent.chmod(0o755)
        self.env["DRIVE_SPEC"] = str(SCRIPT)

    def spawns(self, m):
        f = self.tmp / f"spawns-{m}"
        return f.read_text().split() if f.exists() else []

    def mode(self, m, mode):
        (self.tmp / f"mode-{m}").write_text(mode)

    def log(self, m):
        return str(self.repo / ".git" / "drive-spec" / "spec-10" / "logs" / f"agent-{m}-implementer.log")

    def finished(self, m):
        """Wait until the slice's agent has written its response."""
        for _ in range(600):
            if '"type": "result"' in (Path(self.log(m)).read_text() if Path(self.log(m)).exists() else ""):
                return
            time.sleep(0.05)
        self.fail(f"#{m}'s agent never finished")


class Build(BuildCase):
    """`drive-spec build` drives a sequential run: start, an agent per slice, integrate, land, to done."""

    def agent(self, m):
        return json.loads((self.tmp / f"agent-{m}.json").read_text())

    def test_drives_two_slices_to_done(self):
        self.env.update(HERDR_ENV="1", HERDR_PANE_ID="p1", HERDR_SOCKET_PATH="/tmp/herdr.sock", REX_BLOCK="block:1",
                        CLAUDE_CODE_SESSION_ID="orchestrator", CLAUDE_CODE_MESSAGING_TOKEN="t", CLAUDE_EFFORT="high")
        (self.tmp / "hold-11").write_text("")
        proc = subprocess.Popen([str(SCRIPT), "build", "10", "--sequential"], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        notes = self.repo / ".git" / "drive-spec" / "spec-10"
        log = notes / "logs" / "agent-11-implementer.log"
        for _ in range(400):
            entry = (self.status_file().get("agents") or {}).get("11") if (
                self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").exists() else None
            if entry and entry.get("session_id"):
                break
            time.sleep(0.05)
        else:
            proc.kill()
            self.fail(f"no agent recorded for #11: {proc.communicate()}")
        self.assertEqual({k: entry[k] for k in ("role", "log", "session_id")},
                         {"role": "implementer", "log": str(log), "session_id": "sess-11"})
        self.assertTrue(entry["started_at"])
        os.kill(entry["pid"], 0)
        (self.tmp / "go").write_text("")
        out, err = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 0, out + err)

        events = [re.sub(r" pid \d+", " pid N", re.sub(r"green [0-9a-f]{12}.*", "green SHA", x))
                  for x in out.splitlines()]
        self.assertEqual(events, [
            f"started #11: implementer pid N, log {log}",
            "reported #11: green SHA",
            "integrated #11: merged #100",
            "landed #11",
            f"started #12: implementer pid N, log {notes / 'logs' / 'agent-12-implementer.log'}",
            "reported #12: green SHA",
            "integrated #12: merged #102",
            "landed #12",
            "stop: done"])

        for m in (11, 12):
            a = self.agent(m)
            self.assertEqual(a["argv"][-1], f"Read {notes / f'brief-{m}.md'} and follow it.")
            self.assertEqual(a["argv"][:-1], [*ds.DEFAULT_AGENT[1:], "--model", "opus"])
            self.assertEqual((a["stdin"], a["detached"]), ("", True))
            self.assertEqual([k for k in a["env"] if k.startswith(("HERDR_", "REX_"))], [])
            self.assertNotIn("CLAUDE_CODE_SESSION_ID", a["env"])
            self.assertNotIn("CLAUDE_CODE_MESSAGING_TOKEN", a["env"])
            self.assertIn("CLAUDE_EFFORT", a["env"])
        st = self.gh_state()
        self.assertEqual([st["issues"][n]["state"] for n in ("11", "12")], ["closed", "closed"])
        slice_prs = [p for p in st["pulls"] if p["base"] == "agent/local-spec-10-export"]
        self.assertEqual([(p["head"], p["state"]) for p in slice_prs],
                         [("agent/issue-11-serializer", "closed"), ("agent/issue-12-wire-the-route", "closed")])
        for m, p in zip((11, 12), slice_prs):
            self.assertIn(f"\n\nUnverified:\n- the toast for #{m} shows only in a running app\n- the second line\n\n"
                          f"Deviations:\n- kept the old flag for #{m}", p["body"])
        self.assertEqual(self.git(self.repo, "show", "origin/agent/local-spec-10-export:work-12.txt"), "12")
        status = self.status_file()
        self.assertEqual((status["step"], status["agents"]), ("review", {}))

    def agent_entry(self, m):
        for _ in range(400):
            f = self.repo / ".git" / "drive-spec" / "status" / "spec-10.json"
            entry = (self.status_file().get("agents") or {}).get(str(m)) if f.exists() else None
            if entry and self.spawns(m):
                return entry
            time.sleep(0.05)
        self.fail(f"no agent recorded for #{m}")

    def test_wait_minutes_returns_6_then_a_second_build_adopts(self):
        (self.tmp / "hold-11").write_text("")
        out = self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02")
        self.assertEqual(out.returncode, 6, out.stdout + out.stderr)
        self.assertRegex(out.stdout, r"\Astarted #11: implementer pid \d+, log .*\n")
        self.assertIn("running #11: its implementer is still at work after 0.02 minutes; run this same command "
                      "again to keep waiting", out.stdout)
        pid = self.agent_entry(11)["pid"]
        os.kill(pid, 0)
        again = self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02")
        self.assertEqual(again.returncode, 6, again.stdout + again.stderr)
        self.assertNotIn("started", again.stdout)
        self.assertEqual((self.spawns(11), self.status_file()["agents"]["11"]["pid"]), ([str(pid)], pid))
        (self.tmp / "go").write_text("")
        done = self.run_ds("build", "10", "--sequential")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout.splitlines()[:3],
                         [f"reported #11: {self.agent_report_line(11)}", "integrated #11: merged #100", "landed #11"])
        self.assertEqual((self.spawns(11), len(self.spawns(12))), ([str(pid)], 1))
        self.assertEqual(self.gh_state()["issues"]["11"]["state"], "closed")

    def agent_report_line(self, m):
        log = self.repo / ".git" / "drive-spec" / "spec-10" / "logs" / f"agent-{m}-implementer.log"
        result = [json.loads(x) for x in log.read_text().splitlines() if '"result"' in x][-1]["result"]
        return json.loads(re.search(r"<report>(.*)</report>", result).group(1))["verdictLine"]

    def test_a_stopped_build_leaves_its_agent_running_for_the_next(self):
        (self.tmp / "hold-11").write_text("")
        proc = subprocess.Popen([str(SCRIPT), "build", "10", "--sequential"], cwd=self.repo, env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pid = self.agent_entry(11)["pid"]
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        os.kill(pid, 0)
        self.assertEqual(self.status_file()["agents"]["11"]["pid"], pid)
        again = self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02")
        self.assertEqual(again.returncode, 6, again.stdout + again.stderr)
        self.assertNotIn("started", again.stdout)
        self.assertEqual(self.spawns(11), [str(pid)])

    def test_a_dead_agent_is_restarted_once_on_its_branch(self):
        (self.tmp / "die-11").write_text("")
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertRegex(lines[0], r"^started #11: implementer pid \d+")
        self.assertRegex(lines[1], r"^restarted #11: its implementer died without a report; implementer pid \d+")
        self.assertEqual(len(self.spawns(11)), 2)
        self.assertIn("carry on", (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text())
        self.assertRegex(self.git(self.repo, "show", "origin/agent/local-spec-10-export:partial-11.txt"), r"^11 \d+$")
        self.assertEqual(self.gh_state()["issues"]["11"]["state"], "closed")

    def resumes(self, m):
        f = self.tmp / f"resumes-{m}"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def assert_halted(self, out, m, *reason):
        """`build` halted the slice through `halt`: exit 4, a `halted` line, the label, the comment and the status."""
        self.assertEqual(out.returncode, 4, out.stdout + out.stderr)
        halted = out.stdout.splitlines()[-1]
        self.assertTrue(halted.startswith(f"halted #{m}: "), out.stdout)
        for text in reason:
            self.assertIn(text, halted)
        self.assertEqual(self.gh_state()["issues"][str(m)]["labels"], ["agent:blocked"])
        self.assertEqual(len(self.comments(m)), 1)
        self.assertIn(halted.split(": ", 1)[1], self.comments(m)[0])
        st = self.status_file()
        self.assertEqual((st["state"], st["step"], st["agents"]), ("halted", "build", {}))
        return halted

    def test_a_malformed_report_resumes_the_session_once_for_the_block(self):
        self.mode(11, "malformed")
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertRegex(lines[1], r"^resumed #11: the implementer's report is not JSON .*; implementer pid \d+, "
                                   r"asked for its report only$")
        self.assertRegex(lines[2], r"^reported #11: green [0-9a-f]{12} \(already verified\)$")
        self.assertEqual(lines[3:5], ["integrated #11: merged #100", "landed #11"])
        [argv] = self.resumes(11)
        self.assertEqual(argv[:-5], ds.DEFAULT_AGENT[1:])
        self.assertEqual(argv[-5:-1], ["--resume", "sess-11", "--model", "opus"])
        self.assertIn("Reply with that block only", argv[-1])
        self.assertIn(str(self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md"), argv[-1])
        self.assertEqual(len(self.spawns(11)), 1)

    def test_a_report_leaving_out_a_deleted_test_resumes_the_session_for_it(self):
        self.advance_spec("test_old.py", "x\n")
        self.git(self.wt, "pull", "-q", "--no-rebase", "origin", "agent/local-spec-10-export")
        self.mode(11, "undeclared")
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertRegex(lines[1], r"^resumed #11: .*leave out what judges the change: test_old.py \(a test, "
                                   r"deleted\): name each by its full repo-relative path")
        self.assertEqual(lines[3:5], ["integrated #11: merged #100", "landed #11"])
        self.assertEqual(len(self.resumes(11)), 1)

    def test_a_green_report_from_a_dirty_worktree_sends_the_implementer_back(self):
        self.mode(11, "dirty")
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertRegex(lines[1], rf"^resumed #11: {re.escape(str(self.wt))} has changes no commit has: "
                                   r"work-11.txt, rewritten.txt; log .*; implementer pid \d+, "
                                   r"asked to clear its worktree$")
        self.assertRegex(lines[2], r"^reported #11: green [0-9a-f]{12} \(already verified\)$")
        self.assertEqual(lines[3:5], ["integrated #11: merged #100", "landed #11"])
        [argv] = self.resumes(11)
        self.assertIn("`git status --short` must print nothing", argv[-1])
        self.assertIn("work-11.txt", argv[-1])
        self.assertEqual(len(self.spawns(11)), 1)

    def test_a_worktree_still_dirty_after_the_resume_halts(self):
        self.mode(11, "dirty-stays")
        out = self.run_ds("build", "10", "--sequential")
        self.assertIn("asked to clear its worktree", out.stdout)
        self.assert_halted(out, 11, "its worktree still dirty after one resume", "work-11.txt")
        self.assertEqual((len(self.resumes(11)), self.gh_state()["pulls"]), (1, []))

    def test_a_dirty_worktree_after_a_resume_for_the_report_halts_naming_that_resume(self):
        self.mode(11, "none-then-dirty")
        out = self.run_ds("build", "10", "--sequential")
        self.assertIn("asked for its report only", out.stdout)
        self.assert_halted(out, 11, "its worktree dirty after one resume, which asked for its report only",
                           "rewritten.txt")
        self.assertEqual((len(self.resumes(11)), self.gh_state()["pulls"]), (1, []))

    def test_a_green_report_with_no_run_proof_sends_the_implementer_back_to_run_it(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "runProof": "docs/run.md"}))
        self.mode(11, "proof")
        self.mode(12, "proof")
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertRegex(lines[1], r"^resumed #11: the implementer's report has no `proof`.*; implementer pid \d+, "
                                   r"asked for its proof$")
        self.assertEqual(lines[3:5], ["integrated #11: merged #100", "landed #11"])
        [argv] = self.resumes(11)
        self.assertIn("never `unverified`", argv[-1])
        self.assertIn("\n- Run proof (per `docs/run.md`): ran the export, saw the CSV\n",
                      self.gh_state()["pulls"][0]["body"])

    def test_still_no_run_proof_after_the_resume_halts(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "runProof": "docs/run.md"}))
        self.mode(11, "proof-never")
        out = self.run_ds("build", "10", "--sequential")
        self.assertIn("asked for its proof", out.stdout)
        self.assert_halted(out, 11, "still no proof after one resume")
        self.assertEqual((len(self.resumes(11)), self.gh_state()["pulls"]), (1, []))

    def test_still_no_report_after_the_resume_halts_naming_the_log(self):
        self.mode(11, "none")
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": GATE, "agentResume": ["claude", "--resume", "{session}", "--fork-session=no"]}))
        out = self.run_ds("build", "10", "--sequential")
        self.assertIn("resumed #11: the implementer's report is missing", out.stdout)
        self.assertNotIn("limit", out.stdout)
        self.assert_halted(out, 11, "still no valid report after one resume", f"log {self.log(11)}")
        [argv] = self.resumes(11)
        self.assertEqual(argv[:3], ["--resume", "sess-11", "--fork-session=no"])
        self.assertEqual(self.gh_state()["pulls"], [])

    def test_a_usage_limit_is_waited_out_then_the_session_resumed_with_no_report_resume_spent(self):
        self.mode(11, "limit-once")
        (self.tmp / "limit-11").write_text("6")
        (self.tmp / "hold-11").write_text("")
        self.assertEqual(self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.01").returncode, 6)
        (self.tmp / "go").write_text("")
        self.finished(11)
        out = self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.01")
        self.assertEqual(out.returncode, 6, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertRegex(lines[0], r"^limited #11: its implementer hit a usage limit \(You've hit your 5-hour limit · "
                                   r"resets 1:50pm \(Atlantic/Madeira\)\); it resumes at \S+, wait 1 of 4$")
        self.assertRegex(lines[-1], r"^waiting #11: a usage limit holds its agent until \S+; run this same command "
                                    r"again to keep waiting$")
        entry = self.status_file()["agents"]["11"]
        self.assertEqual((entry["limit_waits"], "resumed" in entry, self.resumes(11)), (1, False, []))
        self.assertGreater(datetime.fromisoformat(entry["limit_until"]), datetime.now(timezone.utc))
        notes = self.tmp / "next-notes"
        notes.mkdir()
        (notes / "run.json").write_text("{}")
        step, command = ds.next_step(types.SimpleNamespace(spec=10, notes=notes, config={}), self.status_file())
        self.assertEqual(step, "build")
        self.assertRegex(command, r"^`drive-spec build 10`, which waits out a usage limit until \S+$")
        self.assertEqual(self.comments(11), [])
        done = self.run_ds("build", "10", "--sequential")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        lines = done.stdout.splitlines()
        self.assertRegex(lines[0], r"^resumed #11: its usage limit has reset; implementer pid \d+$")
        self.assertRegex(lines[1], r"^reported #11: green [0-9a-f]{12}")
        self.assertEqual(lines[2:4], ["integrated #11: merged #100", "landed #11"])
        [argv] = self.resumes(11)
        self.assertEqual(argv[-5:-1], ["--resume", "sess-11", "--model", "opus"])
        self.assertIn("usage limit (You've hit your 5-hour limit", argv[-1])
        self.assertIn(str(self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md"), argv[-1])
        self.assertEqual(len(self.spawns(11)), 1)
        self.assertEqual(self.gh_state()["issues"]["11"]["state"], "closed")

    def test_a_usage_limit_hit_past_the_cap_halts_naming_the_limit(self):
        self.mode(11, "limit-always")
        self.env["DRIVE_SPEC_LIMIT_BACKOFF_SECONDS"] = "0"
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(len([x for x in out.stdout.splitlines() if x.startswith("limited #11: ")]), ds.LIMIT_WAITS)
        self.assert_halted(out, 11, f"its implementer hit a usage limit {ds.LIMIT_WAITS + 1} times in a row: "
                                    "You've hit your 5-hour limit · resets 1:50pm (Atlantic/Madeira)", "log ")
        self.assertEqual((len(self.resumes(11)), len(self.spawns(11))), (ds.LIMIT_WAITS, 1))
        self.assertTrue(all("usage limit" in argv[-1] for argv in self.resumes(11)))

    def test_agent_resume_without_a_session_placeholder_refused(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": GATE, "agentResume": ["claude", "--resume"]}))
        out = self.run_ds("build", "10")
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("`agentResume`", out.stderr)
        self.assertEqual(self.spawns(11), [])

    def test_a_red_report_halts_quoting_its_verdict_line(self):
        self.mode(11, "red")
        out = self.run_ds("build", "10", "--sequential")
        halted = self.assert_halted(out, 11, "its implementer reported red: red ")
        self.assertRegex(halted, r"reported red: red [0-9a-f]{12}: exit 1; log ")
        self.assertEqual((self.resumes(11), self.gh_state()["pulls"]), ([], []))

    def test_a_red_report_the_gate_never_recorded_halts_quoting_its_verdict_line(self):
        self.mode(11, "red-ungated")
        out = self.run_ds("build", "10", "--sequential")
        self.assertIn("reported #11: red: the gate would not start\n", out.stdout)
        self.assert_halted(out, 11, "its implementer reported red: red: the gate would not start")
        self.assertEqual((self.resumes(11), self.gh_state()["pulls"]), ([], []))

    def test_a_failed_tracker_call_while_checking_a_report_fails_without_halting(self):
        (self.tmp / "hold-11").write_text("")
        self.assertEqual(self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02").returncode, 6)
        (self.tmp / "go").write_text("")
        self.finished(11)
        self.edit_state(lambda st: st.update(fail_once=["issues/11"]))
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("HTTP 502 Bad Gateway", out.stderr)
        self.assertNotIn("halted", out.stdout)
        self.assertEqual((self.gh_state()["issues"]["11"]["labels"], self.comments(11)), (["agent:in-progress"], []))
        self.assertEqual((self.status_file()["state"], list(self.status_file()["agents"])), ("running", ["11"]))
        again = self.run_ds("build", "10", "--sequential")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(again.stdout.splitlines()[1:3], ["integrated #11: merged #100", "landed #11"])

    def test_an_integrate_gate_outlasting_the_wait_points_at_build_again(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": (
            'echo run >> "$COUNTER"; if [ -f SLOW ]; then while [ ! -f "$FIX/go-gate" ]; do sleep 0.05; done; fi; '
            'test ! -f RED')}))
        (self.tmp / "hold-11").write_text("")
        self.assertEqual(self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02").returncode, 6)
        (self.tmp / "go").write_text("")
        self.finished(11)
        self.advance_spec("SLOW", "")
        out = self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.05")
        self.assertEqual(out.returncode, 6, out.stdout + out.stderr)
        self.assertNotIn("drive-spec integrate", out.stdout)
        self.assertEqual(out.stdout.splitlines()[-1], f"integrating #11: a gate still runs in {self.wt}; run this same "
                                                      "command again to keep waiting")
        (self.tmp / "go-gate").write_text("")
        done = self.run_ds("build", "10", "--sequential")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout.splitlines()[:2], ["integrated #11: merged #100", "landed #11"])

    def test_a_failed_halt_keeps_the_slice_in_the_map_for_the_next_build(self):
        self.mode(11, "red")
        (self.tmp / "hold-11").write_text("")
        self.assertEqual(self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02").returncode, 6)
        (self.tmp / "go").write_text("")
        self.finished(11)
        self.edit_state(lambda st: st.update(fail_once=["issues/11/labels"]))
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertEqual(list(self.status_file()["agents"]), ["11"])
        again = self.run_ds("build", "10", "--sequential")
        self.assert_halted(again, 11, "its implementer reported red")
        self.assertEqual(len(self.spawns(11)), 1)

    def test_a_failed_land_runs_only_land_on_the_next_build(self):
        (self.tmp / "hold-11").write_text("")
        self.assertEqual(self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02").returncode, 6)
        (self.tmp / "go").write_text("")
        self.finished(11)
        self.edit_state(lambda st: st.update(fail_once=["issues/11/comments"]))
        out = self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("integrated #11: merged #100", out.stdout)
        self.assertTrue(self.status_file()["agents"]["11"]["merged"])
        again = self.run_ds("build", "10", "--sequential")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(again.stdout.splitlines()[0], "landed #11")
        self.assertEqual(len([p for p in self.gh_state()["pulls"] if p["head"].startswith("agent/issue-11-")]), 1)
        self.assertEqual(self.gh_state()["issues"]["11"]["state"], "closed")

    def test_a_second_build_on_the_spec_refuses_while_one_runs(self):
        notes = self.repo / ".git" / "drive-spec" / "spec-10"
        notes.mkdir(parents=True, exist_ok=True)
        with open(notes / "build.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("another `drive-spec build 10` is running", out.stderr)
        self.assertEqual(self.spawns(11), [])

    def test_a_report_sha_not_at_head_halts(self):
        self.mode(11, "behind")
        out = self.run_ds("build", "10", "--sequential")
        self.assert_halted(out, 11, "the report names", f"but {self.wt} is at", f"log {self.log(11)}")
        self.assertEqual((self.resumes(11), self.gh_state()["pulls"]), ([], []))

    def test_a_green_claim_the_gate_never_gave_halts(self):
        self.mode(11, "unverified")
        out = self.run_ds("build", "10", "--sequential")
        self.assert_halted(out, 11, "the report says green", "recorded no gate verdict for it")
        self.assertEqual(self.gh_state()["pulls"], [])

    def test_a_second_death_halts(self):
        (self.tmp / "die-11").write_text("2")
        out = self.run_ds("build", "10", "--sequential")
        self.assertIn("restarted #11", out.stdout)
        self.assert_halted(out, 11, "its implementer died again without a report", f"log {self.log(11)}")
        self.assertEqual(len(self.spawns(11)), 2)

    def test_integrate_red_halts_without_a_retry(self):
        (self.tmp / "hold-11").write_text("")
        proc = subprocess.Popen([str(SCRIPT), "build", "10", "--sequential"], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(400):
            if self.spawns(11):
                break
            time.sleep(0.05)
        self.advance_spec("RED", "")  # lands while the implementer works, so only integrate's merge brings it in
        (self.tmp / "go").write_text("")
        stdout, stderr = proc.communicate(timeout=120)
        out = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
        self.assert_halted(out, 11, "integrate: #11 is red on the spec branch")
        self.assertEqual([p["state"] for p in self.gh_state()["pulls"]], ["open"])
        self.assertEqual(len(self.spawns(11)), 1)

    def test_integrate_refusal_halts_with_its_reason(self):
        self.mode(11, "bodied")
        out = self.run_ds("build", "10", "--sequential")
        self.assert_halted(out, 11, "integrate refused it: commits carry a body", "Build #11")
        self.assertEqual(self.gh_state()["pulls"], [])

    def test_inbox_notes_stop_it_before_anything_starts(self):
        status = self.repo / ".git" / "drive-spec" / "status"
        status.mkdir(parents=True, exist_ok=True)
        (status / "spec-10.inbox.md").write_text("## main advanced: #5\nOverlaps your branch: none\n")
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 5, out.stdout + out.stderr)
        self.assertIn("main advanced: #5", out.stdout)
        self.assertEqual(self.spawns(11), [])
        self.assertFalse((self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").exists())

    def test_brief_runs_the_change_per_the_verify_skill_on_base(self):
        work = self.tmp / "verify-skill"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        (work / ".claude" / "skills" / "verify").mkdir(parents=True)
        self.commit(work, ".claude/skills/verify/SKILL.md", "Start the app.\n", "Add the verify skill")
        self.git(work, "push", "-q", "origin", "main")
        self.git(self.repo, "fetch", "-q", "origin")
        self.assertEqual(self.run_ds("start", "10", "11").returncode, 0)
        brief = (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text()
        self.assertIn("run the change and watch it work, as `.claude/skills/verify/SKILL.md` says", brief)
        self.assertIn("`proof` is one line: what you ran per `.claude/skills/verify/SKILL.md`", brief)
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "runProof": False}))
        self.assertEqual(self.run_ds("start", "10", "11").returncode, 0)
        brief = (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text()
        self.assertNotIn("watch it work", brief)
        self.assertIn("`proof` is `null`.", brief)

    def test_brief_asks_for_the_report_block(self):
        self.assertEqual(self.run_ds("start", "10", "11").returncode, 0)
        brief = (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text()
        self.assertIn('<report>{"sha": ', brief)
        self.assertIn("the last thing in", brief)

    def merges(self, m):
        f = self.tmp / f"merges-{m}"
        return f.read_text().split() if f.exists() else []

    def test_a_conflict_goes_to_a_merger_then_integrates_and_lands(self):
        self.advance_spec("a.txt", "theirs\n")
        target = self.origin_sha("agent/local-spec-10-export")
        (self.tmp / "hold-merge-11").write_text("")
        proc = subprocess.Popen([str(SCRIPT), "build", "10", "--sequential"], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        notes = self.repo / ".git" / "drive-spec" / "spec-10"
        for _ in range(600):
            entry = (self.status_file().get("agents") or {}).get("11") if (
                self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").exists() else None
            if entry and entry.get("role") == "merger" and self.merges(11):
                break
            time.sleep(0.05)
        else:
            proc.kill()
            self.fail(f"no merger recorded for #11: {proc.communicate()}")
        self.assertEqual(entry["log"], str(notes / "logs" / "agent-11-merger.log"))
        self.assertEqual(entry["pid"], int(self.merges(11)[0]))
        brief = (notes / "brief-merge-11.md").read_text()
        for part in [f"Worktree: {self.wt}", f"`git merge {target}`", "conflicted in: a.txt",
                     f"drive-spec verify 10 {self.wt} --wait-minutes 9", "gh api repos/"]:
            self.assertIn(part, brief)
        self.assertNotRegex(brief, r"<[a-z][a-z ]*>|<If ")
        (self.tmp / "go").write_text("")
        out, err = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 0, out + err)
        lines = [re.sub(r" pid \d+", " pid N", x) for x in out.splitlines()]
        self.assertEqual(lines[2:6], [
            f"conflict #11: a.txt; merger pid N, log {notes / 'logs' / 'agent-11-merger.log'}",
            f"resolved #11: its merger merged {target[:12]}",
            "integrated #11: merged #100", "landed #11"])
        self.assertEqual(self.git(self.repo, "show", "origin/agent/local-spec-10-export:a.txt"), "both")
        self.assertEqual((len(self.spawns(11)), len(self.merges(11))), (1, 1))
        self.assertEqual(self.gh_state()["issues"]["11"]["state"], "closed")

    def test_a_merger_that_leaves_the_conflict_halts(self):
        self.advance_spec("a.txt", "theirs\n")
        (self.tmp / "merger-11").write_text("leave")
        out = self.run_ds("build", "10", "--sequential")
        log = str(self.repo / ".git" / "drive-spec" / "spec-10" / "logs" / "agent-11-merger.log")
        self.assert_halted(out, 11, "its merger exited without resolving the conflict", "a merge is in progress",
                           f"log {log}")
        self.assertEqual(len(self.merges(11)), 1)
        self.assertEqual([p["state"] for p in self.gh_state()["pulls"]], ["open"])

    def test_a_second_conflict_after_the_merger_halts(self):
        self.advance_spec("a.txt", "theirs\n")
        (self.tmp / "merger-11").write_text("again")
        out = self.run_ds("build", "10", "--sequential")
        self.assertIn("resolved #11", out.stdout)
        self.assert_halted(out, 11, "a second conflict after its merger", "a.txt")
        self.assertEqual(len(self.merges(11)), 1)
        self.assertEqual([p["state"] for p in self.gh_state()["pulls"]], ["open"])

    def test_missing_agent_refused_before_any_slice_starts(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "agent": ["no-such-agent", "-p"]}))
        out = self.run_ds("build", "10")
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("`no-such-agent`", out.stderr)
        self.assertEqual(out.stdout, "")
        self.assertFalse((self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").exists())


class StatusLock(unittest.TestCase):
    """`status.sh` read-modify-writes the status file under a lock, so concurrent writes never put back an old map."""

    setUp, write = PaneRecord.setUp, PaneRecord.write

    def test_a_write_waits_for_the_lock(self):
        self.write()
        status = self.repo / ".git" / "drive-spec" / "status"
        with open(status / ".spec-10.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for args in (["step=review"], ["--touch"]):
                proc = subprocess.Popen([str(SCRIPT.with_name("status.sh")), "10", *args], cwd=self.repo,
                                        env=self.env)
                time.sleep(0.5)
                self.assertIsNone(proc.poll(), args)
                self.assertEqual(json.loads((status / "spec-10.json").read_text())["step"], "build")
                self.procs = getattr(self, "procs", []) + [proc]
        for proc in self.procs:
            self.assertEqual(proc.wait(timeout=30), 0)
        self.assertEqual(json.loads((status / "spec-10.json").read_text())["step"], "review")


class ParallelBuild(BuildCase):
    """`drive-spec build` in parallel: an agent per frontier line, integration in finish order, the run's endings."""

    def add_13(self, labels=()):
        self.edit_state(lambda st: st["issues"].update(
            {"13": self.issue(13, "Add the button", "## Parent\n\n#10\n", labels)}))

    def events(self, out):
        return [re.sub(r" pid \d+, log .*", "", re.sub(r": green [0-9a-f]{12}.*", "", x)) for x in out.splitlines()]

    def test_slices_finishing_out_of_order_integrate_in_finish_order(self):
        self.add_13()
        for m in (11, 13):
            (self.tmp / f"hold-{m}").write_text("")
        first = self.run_ds("build", "10", "--wait-minutes", "0.02")
        self.assertEqual(first.returncode, 6, first.stdout + first.stderr)
        self.assertEqual(self.events(first.stdout)[:2], ["started #11: implementer", "started #13: implementer"])
        self.assertIn("running #11, #13: their implementers are still at work", first.stdout)
        (self.tmp / "go-13").write_text("")
        self.finished(13)
        time.sleep(0.05)
        (self.tmp / "go-11").write_text("")
        self.finished(11)
        out = self.run_ds("build", "10")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.events(out.stdout), [
            "reported #11", "reported #13",
            "integrated #13: merged #100", "landed #13",
            "integrated #11: merged #102", "landed #11",
            "started #12: implementer", "reported #12", "integrated #12: merged #103", "landed #12",
            "stop: done"])
        merged = sorted((p["merged_at"], p["head"]) for p in self.gh_state()["pulls"] if p["merged_at"])
        self.assertEqual([h for _, h in merged][:3], ["agent/issue-13-add-the-button", "agent/issue-11-serializer",
                                                      "agent/issue-12-wire-the-route"])
        landed = [json.loads(x)["slice"] for x in
                  (self.repo / ".git" / "drive-spec" / "spec-10" / "landed.jsonl").read_text().splitlines()]
        self.assertEqual(landed, [13, 11, 12])
        self.assertEqual([len(self.spawns(m)) for m in (11, 12, 13)], [1, 1, 1])

    def test_sequential_keeps_it_to_one_agent(self):
        self.add_13()
        (self.tmp / "hold-11").write_text("")
        out = self.run_ds("build", "10", "--sequential", "--wait-minutes", "0.02")
        self.assertEqual(out.returncode, 6, out.stdout + out.stderr)
        self.assertEqual(self.spawns(13), [])

    def test_max_lands_that_many_then_finishes_at_the_ceiling(self):
        self.add_13()
        self.run_ds("gate", "10", GATE)
        out = self.run_ds("build", "10", "--max", "1")
        self.assertEqual(out.returncode, 7, out.stdout + out.stderr)
        self.assertEqual(self.events(out.stdout), [
            "started #11: implementer", "reported #11", "integrated #11: merged #100", "landed #11",
            "stop: ceiling, 1 landed this run"])
        self.assertEqual((self.spawns(12), self.spawns(13)), ([], []))
        st = self.status_file()
        self.assertEqual((st["state"], st["step"]), ("paused", "build"))
        self.assertIn("drive-spec paused at maxSlices: 1 of 3 slices landed.", st["summary"])
        self.assertTrue(self.comments(10)[-1].startswith("drive-spec paused at maxSlices"))

    def test_an_integrate_line_is_queued_without_an_agent(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": HELD_GATE}))
        out = self.run_ds("integrate", "10", "11", "--report", NONE, "--wait-minutes", "0.001")
        self.assertEqual(out.returncode, 6, out.stdout + out.stderr)
        wait_for_pid(self.tmp / "held.pid")
        (self.tmp / "go").write_text("")
        out = self.run_ds("build", "10")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.events(out.stdout)[:3],
                         ["queued #11: PR #100 is already open", "integrated #11: merged #100", "landed #11"])
        self.assertNotIn("started #11", out.stdout)
        self.assertEqual((self.spawns(11), len(self.spawns(12))), ([], 1))

    def local_only(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": GATE, "localOnly": {"label": "needs:desktop", "proof": "PROOF.md"}}))
        self.edit_state(lambda st: st["issues"]["11"]["labels"].append("needs:desktop"))
        self.add_13(["needs:desktop"])
        for m in (11, 13):
            (self.tmp / f"proof-{m}").write_text("")

    def test_one_local_only_slice_at_a_time(self):
        self.local_only()
        (self.tmp / "hold-11").write_text("")
        first = self.run_ds("build", "10", "--wait-minutes", "0.02")
        self.assertEqual(first.returncode, 6, first.stdout + first.stderr)
        self.assertEqual(self.events(first.stdout)[0], "started #11: implementer")
        self.assertNotIn("#13", first.stdout)
        self.assertEqual(self.spawns(13), [])
        (self.tmp / "go").write_text("")
        out = self.run_ds("build", "10")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        events = self.events(out.stdout)
        self.assertLess(events.index("landed #11"), events.index("started #13: implementer"))
        self.assertEqual(len(self.spawns(13)), 1)

    def test_a_cloud_session_starts_no_local_only_slice_and_finishes_held(self):
        self.local_only()
        self.env["CLAUDE_CODE_REMOTE"] = "true"
        out = self.run_ds("build", "10")
        self.assertEqual(out.returncode, 7, out.stdout + out.stderr)
        self.assertEqual(out.stdout, "stop: held, only held slices and those they block remain: #11, #13\n")
        self.assertEqual((self.spawns(11), self.spawns(12), self.spawns(13)), ([], [], []))
        st = self.status_file()
        self.assertEqual((st["state"], st["step"]), ("paused", "build"))
        self.assertIn("only held slices remain (#11, #13)", st["summary"])


class WaitingBuild(BuildCase):
    def test_pauses_on_what_waits_outside_the_spec_then_resumes_on_base(self):
        self.edit_state(lambda st: st["issues"].update({"5": self.issue(5, "Fix the factory", "## What\n\nA fix.\n")})
                        or st["issues"]["12"].update(body="## Parent\n\n#10\n\n## Blocked by\n\n#11\n#5\n"))
        self.run_ds("gate", "10", GATE)
        self.run_ds("preview", "10", "--sequential")
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 7, out.stdout + out.stderr)
        self.assertEqual(out.stdout.splitlines()[-1],
                         "stop: waiting, what is left waits on issues outside the spec: #5 (for #12)")
        self.assertEqual(self.spawns(12), [])
        first = "drive-spec paused: what is left waits on issues outside the spec: #5 (for #12). Resume once they close."
        self.assertEqual(self.comments(10)[-1], first + "\n`/drive-spec 10`")
        st = self.status_file()
        self.assertEqual((st["state"], st["step"], st["summary"], st["next"]),
                         ("paused", "build", first, "drive-spec build 10 --sequential"))
        self.assertIn("next: drive-spec build 10 --sequential (the run is paused", self.run_ds("next", "10").stdout)

        work = self.tmp / "base-fix"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, "fix.txt", "fixed\n", "Fix the factory")
        self.git(work, "push", "-q", "origin", "main")
        self.edit_state(lambda st: st["issues"]["5"].update(state="closed"))
        out = self.run_ds("build", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(len(self.spawns(12)), 1)
        self.assertEqual(self.git(self.repo, "show", "origin/agent/local-spec-10-export:fix.txt"), "fixed")


class UsageLimit(unittest.TestCase):
    """`usage_limit` reads a usage or rate limit off the agent's last run, with the reset it names."""

    LINE = "You've hit your 5-hour limit · resets 1:50pm (Atlantic/Madeira)"

    def log(self, *events):
        d = Path(tempfile.mkdtemp(prefix="drive-spec-limit-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        f = d / "agent.log"
        f.write_text("".join(json.dumps(e) + "\n" for e in events))
        os.utime(f, (1796648000, 1796648000))
        return f

    def init(self):
        return {"type": "system", "subtype": "init", "session_id": "s"}

    def limit(self, **extra):
        return {"type": "result", "is_error": True, "api_error_status": 429, "api_error": "usage_limit_reached",
                "result": self.LINE, **extra}

    def test_reads_the_reset_from_the_rejected_rate_limit_event(self):
        event = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1796651400}}
        hit = ds.usage_limit(self.log(self.init(), event, self.limit()))
        self.assertEqual((hit["why"], hit["resets"]), (self.LINE, datetime.fromtimestamp(1796651400, timezone.utc)))

    def test_reads_the_reset_from_the_error_line_when_no_event_names_it(self):
        hit = ds.usage_limit(self.log(self.init(), self.limit()))
        self.assertEqual(hit["resets"], datetime(2026, 12, 7, 13, 50, tzinfo=timezone.utc))

    def test_a_429_with_no_reset_named_has_none(self):
        hit = ds.usage_limit(self.log(self.init(), {"type": "result", "is_error": True, "api_error_status": 429,
                                                    "result": "API Error: 429 rate_limit_error"}))
        self.assertEqual((hit["why"], hit["resets"]), ("API Error: 429 rate_limit_error", None))

    def test_a_report_or_a_limit_in_an_earlier_run_is_no_limit(self):
        report = {"type": "result", "subtype": "success", "result": "I saw no rate limit.\n\n<report>{}</report>"}
        self.assertIsNone(ds.usage_limit(self.log(self.init(), report)))
        self.assertIsNone(ds.usage_limit(self.log(self.init(), self.limit(), self.init(), report)))


class Guarded(unittest.TestCase):
    def test_gate_paths(self):
        cases = {
            "scripts/verify.sh": {"scripts/verify.sh"},
            "yarn typecheck && yarn test": {"package.json"},
            "./bin/rails test; make lint": {"bin/rails", "Makefile"},
            'FOO=1 python3 -m unittest -s "$DIR" | tee /tmp/x.log': set(),
            "test ! -f RED": set(),
        }
        for gate, paths in cases.items():
            with self.subTest(gate=gate):
                self.assertEqual(ds.gate_paths(gate), paths | {".claude/drive-spec.json"})

    def test_test_paths(self):
        for path in ("test_a.py", "a/test_b.py", "tests/x.rb", "spec/models/a_spec.rb", "src/a.test.ts",
                     "src/a.spec.js", "pkg/a_test.go", "src/__tests__/a.js"):
            self.assertTrue(ds.TEST_PATH.search(path), path)
        for path in ("src/attest.py", "latest/a.py", "inspect.py", "contest_a.py"):
            self.assertFalse(ds.TEST_PATH.search(path), path)


class Report(unittest.TestCase):
    """The report block an implementer ends with, parsed and checked with the standard library."""

    GOOD = {"sha": "a" * 40, "verdict": "green", "verdictLine": "green aaaaaaaaaaaa", "deviations": [],
            "unverified": ["x"], "proof": None}

    def parse(self, text, local=False):
        return ds.parse_report(text, local, Path("/n/agent.log"))

    def test_the_last_block_parses(self):
        self.assertEqual(self.parse(f"done\n<report>{json.dumps(self.GOOD)}</report>\n"), self.GOOD)

    def test_text_form_for_integrate(self):
        self.assertEqual(ds.report_text(dict(self.GOOD, deviations=["a", "- b"])),
                         "Deviations:\n- a\n- b\nUnverified:\n- x")
        self.assertEqual(ds.report_text(dict(self.GOOD, unverified=[], proof="ran it")),
                         "Deviations:\nnone\nUnverified:\nnone\nProof:\nran it")

    def test_refusals(self):
        bad = [
            "no block",
            f"<report>{json.dumps(self.GOOD)}</report> and more after",
            "<report>{not json}</report>",
            f"<report>{json.dumps({k: v for k, v in self.GOOD.items() if k != 'unverified'})}</report>",
            f"<report>{json.dumps(dict(self.GOOD, verdict='amber'))}</report>",
            f"<report>{json.dumps(dict(self.GOOD, deviations='none'))}</report>",
            f"<report>{json.dumps(dict(self.GOOD, unverified=[1]))}</report>",
            f"<report>{json.dumps(dict(self.GOOD, proof='ran it'))}</report>",
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ds.Failed) as e:
                self.parse(text)
            self.assertIn("/n/agent.log", str(e.exception))

    def test_example_config_holds_the_default_agent(self):
        example = json.loads(SCRIPT.with_name("drive-spec.example.json").read_text())
        self.assertEqual(example["agent"], ds.DEFAULT_AGENT)
        self.assertEqual(example["agentResume"], ds.DEFAULT_AGENT_RESUME)
        self.assertEqual(example["models"], ds.DEFAULT_MODELS)

    def test_each_role_runs_on_its_model(self):
        from types import SimpleNamespace
        run = SimpleNamespace(config={"models": {"merger": "haiku"}})
        self.assertEqual(ds.with_model(run, "merger", ["claude", "-p"]), ["claude", "-p", "--model", "haiku"])
        self.assertEqual(ds.with_model(run, "implementer", ["claude", "-p"]), ["claude", "-p", "--model", "opus"])
        self.assertEqual(ds.with_model(run, "merger", ["claude", "--model", "x"]), ["claude", "--model", "x"])
        self.assertEqual(ds.with_model(run, "merger", ["codex", "exec"]), ["codex", "exec"])
        self.assertEqual(ds.subagent(run, "qa", "QA"), "QA subagent on model `sonnet`")
        for bad in ({"designer": "opus"}, {"qa": ""}, ["opus"]):
            with self.subTest(models=bad), self.assertRaises(ds.Failed):
                ds.model_of(SimpleNamespace(config={"models": bad}), "qa")

    def test_proof_required_on_a_local_only_slice(self):
        for proof in (None, "", "  "):
            with self.subTest(proof=proof), self.assertRaises(ds.NoProof):
                self.parse(f"<report>{json.dumps(dict(self.GOOD, proof=proof))}</report>", local=True)
        red = dict(self.GOOD, verdict="red")
        self.assertEqual(self.parse(f"<report>{json.dumps(red)}</report>", local=True), red)
        good = dict(self.GOOD, proof="ran it")
        self.assertEqual(self.parse(f"<report>{json.dumps(good)}</report>", local=True), good)


class Finish(Cli):
    def test_halt(self):
        out = self.run_ds("halt", "10", "11", "the", "export", "test", "fails.")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.gh_state()["issues"]["11"]["labels"], ["agent:blocked"])
        self.assertEqual(self.comments(11), [f"drive-spec halted here: the export test fails. Worktree kept at "
                                             f"{self.wt}. Resume with `/drive-spec 10` after fixing."])
        self.assertEqual(self.comments(10)[0], "drive-spec halted on #11: the export test fails.\n`/drive-spec 10`")
        st = self.status_file()
        self.assertEqual((st["state"], st["step"], st["next"]), ("halted", "build", "/drive-spec 10"))

    def test_done_needs_every_slice_closed(self):
        out = self.run_ds("finish", "10", "done")
        self.assertEqual(out.returncode, 2)
        self.assertIn("#11, #12 still open", out.stderr)
        self.assertEqual(self.comments(10), [])

    def test_done_needs_qa_of_the_spec_head(self):
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        out = self.run_ds("finish", "10", "done")
        self.assertEqual(out.returncode, 2)
        self.assertIn("no `qa-pr done` comment on PR #101 names", out.stderr)
        self.assertIn("`drive-spec qa 10`, then hand the prompt it prints to a QA subagent", out.stderr)
        self.assertNotIn("/qa-pr", out.stderr)
        self.qa_done(failed=1)
        self.assertIn("failed", self.run_ds("finish", "10", "done").stderr)

    def test_done(self):
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        self.qa_done()
        out = self.run_ds("finish", "10", "done")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("drive-spec done: all 2 slices landed, review clean. Spec PR #101.", self.comments(10))
        st = self.status_file()
        self.assertEqual((st["state"], st["step"], st["next"]), ("done", "qa-pr", "none"))

    def test_done_without_qa_when_qa_is_off(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "qa": False}))
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        out = self.run_ds("finish", "10", "done")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("drive-spec done: all 2 slices landed, review clean. Spec PR #101.", self.comments(10))

    def test_conflicts_post_the_list(self):
        self.assertEqual(self.run_ds("finish", "10", "conflicts").returncode, 2)
        notes = self.repo / ".git" / "drive-spec" / "spec-10"
        notes.mkdir(parents=True, exist_ok=True)
        (notes / "conflicts.md").write_text("- #11 says CSV; #12 says JSON\n")
        self.assertEqual(self.run_ds("finish", "10", "conflicts").returncode, 0)
        self.assertEqual(self.comments(10)[0], "drive-spec halted before building: the spec and its slices "
                                               "disagree.\n`/drive-spec 10`\n\n- #11 says CSV; #12 says JSON")
        self.assertEqual(self.status_file()["step"], "explore")

    def test_held_and_review_halt(self):
        self.assertEqual(self.run_ds("finish", "10", "held").returncode, 2)
        out = self.run_ds("finish", "10", "halted", "--why", "fix pass red", "--step", "review-pr",
                          "--resume", "/review-fix-pr 101")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.comments(10)[0], "drive-spec halted: fix pass red.\n`/review-fix-pr 101`")

    def test_refused(self):
        self.assertEqual(self.run_ds("finish", "10", "refused").returncode, 2)
        self.edit_state(lambda st: st["issues"]["10"].update(body="## Parent\n\n#1\n"))
        self.assertEqual(self.run_ds("finish", "10", "refused").returncode, 0)
        self.assertTrue(self.comments(10)[0].startswith("drive-spec refused #10: #10 has a ## Parent of its own"))
        self.assertEqual(self.status_file()["step"], "guard")


DISPATCH = SCRIPT.parent.parent / "dispatch" / "dispatch"
STATUS_DOC = SCRIPT.with_name("STATUS.md").read_text()


class DispatcherCase(Cli):
    """What the script writes is what the dispatcher reads: the contract in STATUS.md, read by `dispatch`."""

    def setUp(self):
        super().setUp()
        for name, out in (("herdr", "{}"), ("rex", "{}"), ("claude", "[]")):
            f = self.tmp / "bin" / name
            f.write_text(f"#!/bin/sh\necho '{out}'\n")
            f.chmod(0o755)
        self.env.update(HERDR_ENV="1", DISPATCH_MUX="herdr")

    def row(self):
        st = self.status_file()
        steps = re.search(r"`step` is the step's name: (.*)\.", STATUS_DOC).group(1)
        self.assertIn(f"`{st['step']}`", steps)
        self.assertIn(f"| `{st['state']}` |", STATUS_DOC.split("| `state` |", 1)[1].split("\n\n", 1)[0])
        for key in ("step", "state", "summary", "next"):
            self.assertTrue(st.get(key), key)
        self.assertNotIn("\n", st["summary"])
        out = subprocess.run([str(DISPATCH), "--repo", str(self.repo), "status", "--json"], capture_output=True,
                             text=True, env=self.env)
        self.assertEqual(out.returncode, 0, out.stderr)
        return next(r for r in json.loads(out.stdout) if str(r["spec"]) == "10")


class Dispatcher(DispatcherCase):
    def test_landing_is_running_with_branch_and_pr(self):
        self.land_11()
        st = self.status_file()
        self.assertEqual((st["branch"], st["pr_url"]),
                         ("agent/local-spec-10-export", "https://github.com/acme/app/pull/101"))
        self.assertEqual((self.row()["state"], self.row()["summary"]), ("running", "landed 1/2"))

    def test_start_is_running(self):
        self.run_ds("start", "10", "11")
        self.assertEqual(self.row()["state"], "running")
        self.assertEqual(self.status_file()["branch"], "agent/local-spec-10-export")

    def test_halt_relays_why_and_resume(self):
        self.run_ds("halt", "10", "11", "export test red")
        r = self.row()
        self.assertEqual((r["attention"], r["detail"]),
                         ("HALT", "drive-spec halted on #11: export test red. → /drive-spec 10"))

    def test_review_halt_resumes_with_review_fix_pr(self):
        self.land_11()
        self.run_ds("finish", "10", "halted", "--why", "fix pass red", "--step", "review-pr",
                    "--resume", "/review-fix-pr 101")
        r = self.row()
        self.assertEqual((r["attention"], r["step"]), ("HALT", "review-pr"))
        self.assertTrue(r["detail"].endswith("→ /review-fix-pr 101"))

    def test_pauses(self):
        self.run_ds("gate", "10", GATE)
        self.land_11()
        self.run_ds("finish", "10", "ceiling")
        r = self.row()
        self.assertEqual((r["attention"], r["detail"]),
                         ("PAUSE", "drive-spec paused at maxSlices: 1 of 2 slices landed. → /drive-spec 10"))

    def test_done_relays_the_pr_and_clears_a_question(self):
        self.land_11()
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "question=keep CSV?", "question_blocking=false"],
                       cwd=self.repo, env=self.env)
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        self.qa_done()
        self.run_ds("finish", "10", "done")
        r = self.row()
        self.assertEqual((r["attention"], r["detail"], r["step"]),
                         ("PR", "https://github.com/acme/app/pull/101", "qa-pr"))
        self.assertIsNone(self.status_file()["question"])

    def test_done_with_review_leftovers(self):
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        self.qa_done()
        out = subprocess.run([str(SCRIPT), "finish", "10", "done", "--left", "-"], cwd=self.repo, env=self.env,
                             input="- rename ExportJob\n", capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.comments(10)[-1], "drive-spec done: all 2 slices landed, review left findings open. "
                                                "Spec PR #101.\n\nLeft from review:\n- rename ExportJob")
        self.assertEqual(self.row()["attention"], "PR")
        self.assertEqual(self.run_ds("finish", "10", "held", "--left", "x").returncode, 2)

    def test_done_records_what_the_spec_prs_review_and_qa_caught(self):
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        self.qa_done()
        self.edit_state(lambda st: (st.update(review_comments={"101": [
            {"id": 7, "path": "a.txt", "line": 1, "body": "The export drops\nthe header row.", "html_url": "u7",
             "in_reply_to_id": None},
            {"id": 8, "path": "a.txt", "line": 1, "body": "Fixed.", "html_url": "u8", "in_reply_to_id": 7}]}),
            st["comments"].append({"id": 991, "issue": 101, "body":
                "qa-pr done at 000000000000: 1 passed, 1 failed, 0 not verified.\n\n### 1. Export a report — passed\n"
                "Saw: a file\n\n### 2. Export an empty report — failed\nURL: /r\nSaw: a 500 page\n\n"
                "## Not verified\n"})))
        out = self.run_ds("finish", "10", "done")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("recorded 2 miss(es)", out.stdout)
        self.assertEqual(self.run_ds("misses").stdout,
                         "- #10 PR #101 review `a.txt:1`: The export drops the header row. (u7)\n"
                         "- #10 PR #101 qa: Export an empty report: saw a 500 page\n")
        self.assertNotIn("recorded", self.run_ds("finish", "10", "done").stdout)
        self.assertEqual(len(json.loads(self.run_ds("misses", "10", "--json").stdout)), 2)
        self.assertEqual(self.run_ds("misses", "11").stdout, "no misses recorded\n")

    def test_a_session_under_another_config_dir_is_seen(self):
        run_dir = self.tmp / "claude-on"
        (self.tmp / "bin" / "claude").write_text(
            f'#!/bin/sh\nif [ "$CLAUDE_CONFIG_DIR" = "{run_dir}" ]; then\n'
            f'echo \'[{{"sessionId": "run-1", "cwd": "{self.repo}", "name": "drive-spec-10", "status": "busy"}}]\'\n'
            "else echo '[]'; fi\n")
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "step=build", "state=running", "summary=landed 0/2",
                        "next=x"], cwd=self.repo, env=dict(self.env, CLAUDE_CODE_SESSION_ID="run-1",
                                                           CLAUDE_CONFIG_DIR=str(run_dir)))
        self.assertEqual(self.status_file()["config_dir"], str(run_dir))
        self.env["CLAUDE_CONFIG_DIR"] = str(self.tmp / "claude-default")
        self.assertEqual(self.row()["session"], "busy")

    def test_review_reads_as_begun_once_the_frontier_stops_on_done(self):
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        self.land_11()
        r = self.row()
        self.assertEqual((r["step"], r["summary"]), ("review", "landed 2/2; reviewing the spec branch"))
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "step=build"], cwd=self.repo, env=self.env)
        self.assertEqual(self.run_ds("frontier", "10").stdout, "stop: done\n")
        self.assertEqual(self.status_file()["step"], "review")
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "summary=review round 2"], cwd=self.repo, env=self.env)
        self.run_ds("frontier", "10")
        self.assertEqual(self.status_file()["summary"], "review round 2")

    def test_launch_resumes_an_idle_pane_with_the_runs_next_command(self):
        prompts = self.tmp / "prompts"
        (self.tmp / "bin" / "herdr").write_text(
            '#!/bin/sh\nif [ "$1 $2" = "agent list" ]; then\n'
            f'echo \'{{"result": {{"agents": [{{"pane_id": "p1", "agent_status": "{{STATUS}}"}}]}}}}\'\n'
            f'else echo "$@" >> {prompts}; echo "{{}}"; fi\n')
        herdr = self.tmp / "bin" / "herdr"
        template = herdr.read_text()
        env = dict(self.env, HERDR_PANE_ID="p1", XDG_STATE_HOME=str(self.tmp / "state"),
                   DISPATCH_MAX_CPU="101", DISPATCH_MAX_MEMORY="101", DISPATCH_MAX_LOAD="9999")

        def launch(status):
            herdr.write_text(template.replace("{STATUS}", status))
            prompts.unlink(missing_ok=True)
            out = subprocess.run([str(DISPATCH), "--repo", str(self.repo), "launch", "10"], capture_output=True,
                                 text=True, env=env)
            self.assertEqual(out.returncode, 0, out.stderr)
            return out.stdout.strip(), prompts.read_text().strip() if prompts.exists() else None

        self.env["HERDR_PANE_ID"] = "p1"
        self.run_ds("finish", "10", "halted", "--why", "fix pass red", "--step", "review-pr",
                    "--resume", "/review-fix-pr 101")
        self.assertEqual(launch("working"), ("10 already running in p1", None))
        self.assertEqual(launch("done"), ("10 resumed in p1 with /review-fix-pr 101", "agent prompt p1 /review-fix-pr 101"))
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "state=running", "step=build"], cwd=self.repo, env=env)
        self.assertEqual(launch("idle"), ("10 resumed in p1 with /drive-spec 10", "agent prompt p1 /drive-spec 10"))

    def test_load_above_its_limit_blocks_a_launch(self):
        env = dict(self.env, DISPATCH_MAX_CPU="101", DISPATCH_MAX_MEMORY="101", DISPATCH_MAX_LOAD="-1")
        out = subprocess.run([str(DISPATCH), "--repo", str(self.repo), "admit"], capture_output=True, text=True,
                             env=env)
        self.assertRegex(out.stdout, r"\nblocked: load \d+\.\d > -1\n$")

    def test_refusal_halts_at_guard(self):
        self.edit_state(lambda st: st["issues"]["10"].update(body="## Parent\n\n#1\n"))
        self.run_ds("finish", "10", "refused")
        r = self.row()
        self.assertEqual((r["attention"], r["step"]), ("HALT", "guard"))


class Open(DispatcherCase):
    def remove_spec_worktree(self):
        self.git(self.repo, "worktree", "remove", str(self.spec_wt))

    def test_fresh_spec_branch_is_cut_from_base_and_pushed(self):
        self.edit_state(lambda st: st["issues"].update({
            "30": self.issue(30, "Import reports!", "## Problem\n"),
            "31": self.issue(31, "Parse the file", "## Parent\n\n#30\n")}))
        out = self.run_ds("open", "30", "--base", "main")
        self.assertEqual(out.returncode, 0, out.stderr)
        wt = self.repo / ".claude" / "worktrees" / "spec-30"
        self.assertEqual(out.stdout, f"worktree {wt} on agent/local-spec-30-import-reports (cut from origin/main)\n")
        self.assertEqual(self.origin_sha("agent/local-spec-30-import-reports"), self.origin_sha("main"))
        st = json.loads((self.repo / ".git" / "drive-spec" / "status" / "spec-30.json").read_text())
        self.assertEqual((st["step"], st["branch"], st["base"]), ("preview", "agent/local-spec-30-import-reports", "main"))

    def test_resume_takes_origin(self):
        self.remove_spec_worktree()
        self.advance_spec("other.txt", "o\n")
        out = self.run_ds("open", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("(resumed)", out.stdout)
        self.assertEqual(self.git(self.spec_wt, "rev-parse", "HEAD"), self.origin_sha("agent/local-spec-10-export"))
        self.assertEqual(self.row()["step"], "preview")

    def test_resume_keeps_unpushed_local_commits(self):
        head = self.commit(self.spec_wt, "merged-base.txt", "m\n", "Merge main")
        self.remove_spec_worktree()
        out = self.run_ds("open", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.origin_sha("agent/local-spec-10-export"), head)

    def test_existing_worktree_pulls(self):
        self.advance_spec("other.txt", "o\n")
        out = self.run_ds("open", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("(reused)", out.stdout)
        self.assertTrue((self.spec_wt / "other.txt").exists())

    def test_bootstrap_until_one_succeeds(self):
        boot = Path(f"{self.counter}.boot")
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"bootstrap": 'echo b >> "$COUNTER.boot"; echo noisy output; test -f "$FIX/fixed"'}))
        out = self.run_ds("open", "10")
        self.assertEqual(out.returncode, 1)
        self.assertIn("bootstrap exited 1", out.stderr)
        self.assertIn("noisy output", out.stdout)
        (self.tmp / "fixed").write_text("")
        out = self.run_ds("open", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("noisy output", out.stdout)
        self.assertIn("bootstrapped spec-10", out.stdout)
        self.run_ds("open", "10")
        self.assertEqual(boot.read_text(), "b\nb\n")
        self.remove_spec_worktree()
        self.run_ds("open", "10")
        self.assertEqual(boot.read_text(), "b\nb\nb\n")

    WAIT = 'for i in $(seq 600); do test -f "$FIX/go" && break; sleep 0.1; done'

    def test_open_waits_a_bounded_time_for_a_long_bootstrap(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"bootstrap": 'echo b >> "$COUNTER.boot"; echo installing gems; ' + self.WAIT}))
        out = self.run_ds("open", "10", "--wait-minutes", "0.01")
        self.assertEqual(out.returncode, 6, out.stderr)
        self.assertIn("bootstrap of spec-10 still running", out.stdout)
        self.assertIn("installing gems", out.stdout)
        self.assertRegex(out.stdout, r"; deepest command: \(?(sleep|sh|bash|seq)")
        out = self.run_ds("open", "10", "--wait-minutes", "0.01")
        self.assertEqual(out.returncode, 6, out.stderr)
        (self.tmp / "go").write_text("")
        out = self.run_ds("open", "10", "--wait-minutes", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("bootstrapped spec-10", out.stdout)
        self.assertEqual(Path(f"{self.counter}.boot").read_text(), "b\n")
        self.assertEqual(self.status_file()["step"], "preview")

    def test_start_waits_a_bounded_time_for_a_long_bootstrap(self):
        self.run_ds("gate", "10", GATE)
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "bootstrap": self.WAIT}))
        self.git(self.repo, "worktree", "remove", "--force", str(self.wt))
        out = self.run_ds("start", "10", "11", "--wait-minutes", "0.01")
        self.assertEqual(out.returncode, 6, out.stderr)
        self.assertIn("bootstrap of issue-11 still running", out.stdout)
        (self.tmp / "go").write_text("")
        out = self.run_ds("start", "10", "11", "--wait-minutes", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("next: an implementer subagent", out.stdout)

    def test_refusals(self):
        self.git(self.spec_wt, "checkout", "-q", "-b", "elsewhere")
        out = self.run_ds("open", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("is on elsewhere", out.stderr)
        self.edit_state(lambda st: st["issues"]["10"].update(body="## Parent\n\n#1\n"))
        self.assertEqual(self.run_ds("open", "10").returncode, 2)


class Confirm(DispatcherCase):
    def close_12(self):
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))

    def test_refuses_with_an_open_slice(self):
        self.land_11()
        out = self.run_ds("confirm", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("#12", out.stderr)

    def test_closes_the_spec_with_verification_unverified_and_deviations(self):
        out = self.run_ds("integrate", "10", "11", "--report",
                          "Deviations:\n- export runs inline, no job\nUnverified:\n- the download in Safari")
        self.assertEqual(out.returncode, 0, out.stderr)
        slice_head = self.origin_sha("agent/issue-11-serializer")
        self.run_ds("land", "10", "11")
        self.close_12()
        out = self.run_ds("confirm", "10", "--left", "- rename ExportJob")
        self.assertEqual(out.returncode, 0, out.stderr)
        spec_pr = self.gh_state()["pulls"][1]
        head = self.origin_sha("agent/local-spec-10-export")
        self.assertEqual(re.sub(r" at \S+", " at T", spec_pr["body"]),
                         "Refs #10\n\nSlices, in build order:\n- #11 Create the serializer\n- #12 Wire the route\n\n"
                         f"Verification:\n- Gate: `{GATE}`\n- Spec branch: green {head[:12]} at T\n"
                         f"- #11 Create the serializer (#100): green {slice_head[:12]} at T\n"
                         "- #12 Wire the route: closed without a slice PR\n\n"
                         "Unverified:\n\n#11 Create the serializer\n- the download in Safari\n\n"
                         "Deviations:\n\n#11 Create the serializer\n- export runs inline, no job\n\n"
                         "Left from review:\n- rename ExportJob")
        self.assertTrue(spec_pr["draft"])
        r = self.row()
        self.assertEqual((r["step"], r["pr_url"]), ("cleanup", "https://github.com/acme/app/pull/101"))

    def test_refuses_an_unverified_spec_head(self):
        self.edit_state(lambda st: [st["issues"][n].update(state="closed") for n in ("11", "12")])
        out = self.run_ds("confirm", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("not verified green", out.stderr)

    def test_no_deviations_and_opens_a_missing_spec_pr(self):
        self.edit_state(lambda st: [st["issues"][n].update(state="closed") for n in ("11", "12")])
        self.run_ds("verify", "10", str(self.spec_wt))
        out = self.run_ds("confirm", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        spec_pr = self.gh_state()["pulls"][0]
        self.assertEqual((spec_pr["base"], spec_pr["draft"]), ("main", True))
        self.assertTrue(spec_pr["body"].startswith("Refs #10\n"))
        self.assertTrue(spec_pr["body"].endswith("Deviations: none"))


class Cleanup(DispatcherCase):
    def finish_slices(self):
        self.run_ds("gate", "10", GATE)
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))

    def test_pr_review_puts_review_fix_pr_before_qa(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "prReview": True}))
        self.finish_slices()
        self.assertEqual(self.run_ds("cleanup", "10").returncode, 0)
        self.assertEqual(self.row()["step"], "review-pr")
        self.assertIn("`/review-fix-pr 101`, then `drive-spec qa 10`", self.run_ds("next", "10").stdout)

    def test_a_plan_after_cleanup_still_finds_the_slices(self):
        self.finish_slices()
        self.run_ds("plan", "10")
        self.assertEqual(self.run_ds("cleanup", "10").returncode, 0)
        out = self.run_ds("plan", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#12", out.stdout)

    def test_removes_worktrees_and_notes(self):
        self.finish_slices()
        stray = self.slice(12, "route")
        out = self.run_ds("cleanup", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "removed spec-10, issue-12, notes\nhttps://github.com/acme/app/pull/101\n")
        self.assertFalse(self.spec_wt.exists() or stray.exists())
        self.assertFalse((self.repo / ".git" / "drive-spec" / "spec-10").exists())
        self.assertTrue((self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").exists())
        self.assertEqual(self.origin_sha("agent/local-spec-10-export"),
                         self.git(self.repo, "rev-parse", "agent/local-spec-10-export"))
        r = self.row()
        self.assertEqual((r["step"], r["state"], r["pr_url"]), ("qa-pr", "running", "https://github.com/acme/app/pull/101"))
        self.assertTrue(self.status_file()["summary"].endswith("; QA of PR #101"))
        self.assertIn("a QA subagent on model `sonnet`", self.run_ds("next", "10").stdout)
        out = self.run_ds("qa", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        qa_skill = Path(SCRIPT).resolve().parent.parent / "qa-pr" / "SKILL.md"
        prompt = f"Read {qa_skill} and follow it for `/qa-pr 101`. Report back the comment URL, its first line, and each failed scenario's title."
        self.assertEqual(out.stdout, f"next: a QA subagent on model `sonnet` with the prompt `{prompt}`; then `drive-spec finish 10 done`\n")
        r = self.row()
        self.assertEqual((r["step"], r["state"]), ("qa-pr", "running"))
        self.assertIn(f"a QA subagent on model `sonnet` with the prompt `{prompt}`, then `drive-spec finish 10 done`",
                      self.run_ds("next", "10").stdout)

    def test_qa_off_points_at_finish(self):
        self.finish_slices()
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "qa": False}))
        out = self.run_ds("qa", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "next: drive-spec finish 10 done (qa off in .claude/drive-spec.json)\n")
        self.assertEqual(self.row()["step"], "qa-pr")
        self.assertIn("`drive-spec finish 10 done`", self.run_ds("next", "10").stdout)

    def test_stops_a_gate_still_running_in_a_worktree_and_names_the_rest(self):
        self.finish_slices()
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": HELD_GATE}))
        self.run_ds("gate", "10", HELD_GATE)
        self.assertEqual(self.run_ds("verify", "10", str(self.spec_wt), "--wait-minutes", "0.001").returncode, 6)
        gate = wait_for_pid(self.tmp / "held.pid")
        left = subprocess.Popen(["sleep", "60"], cwd=self.spec_wt)
        out = self.run_ds("cleanup", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, r"stopped the gate on [0-9a-f]{12} in spec-10")
        self.assertIn(f"still running in spec-10, not stopped: pid {left.pid} sleep 60", out.stdout)
        assert_gone(self, gate)
        left.kill()
        left.wait()

    def test_refuses_with_an_open_slice(self):
        out = self.run_ds("cleanup", "10")
        self.assertEqual(out.returncode, 2)
        self.assertTrue(self.wt.exists())

    def test_refuses_to_lose_spec_work(self):
        self.finish_slices()
        (self.spec_wt / "wip.txt").write_text("w")
        self.assertIn("uncommitted", self.run_ds("cleanup", "10").stderr)
        self.git(self.spec_wt, "add", "wip.txt")
        self.git(self.spec_wt, "commit", "-qm", "Fix a review finding")
        self.assertIn("push them first", self.run_ds("cleanup", "10").stderr)
        self.assertTrue(self.spec_wt.exists())


class Boundaries(DispatcherCase):
    """Steps 1, 2, 4, 5 and 7 end in a status write; the steps after the spec branch exists read the inbox first."""

    def note(self, text="## main advanced: #5\nOverlaps your branch: none\n"):
        status = self.repo / ".git" / "drive-spec" / "status"
        status.mkdir(parents=True, exist_ok=True)
        (status / "spec-10.inbox.md").write_text(text)

    def notes(self):
        return self.repo / ".git" / "drive-spec" / "spec-10"

    def close_all(self):
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        self.git(self.spec_wt, "pull", "-q", "origin", "agent/local-spec-10-export")

    def test_gate_resolves_the_base_afresh(self):
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "base=develop", "step=done", "state=done",
                        "question=old?"], cwd=self.repo, env=self.env)
        self.assertEqual(self.run_ds("gate", "10", GATE).returncode, 0)
        st = self.status_file()
        self.assertEqual((st["step"], st["state"], st["base"], st["question"]), ("guard", "running", "main", None))
        self.run_ds("gate", "10", GATE, "--base", "release")
        self.assertEqual(self.status_file()["base"], "release")
        self.assertEqual(self.row()["step"], "guard")

    def test_plan_writes_guard_once(self):
        self.run_ds("plan", "10")
        self.assertFalse((self.repo / ".git" / "drive-spec" / "status" / "spec-10.json").exists())
        self.run_ds("gate", "10", GATE)
        self.run_ds("plan", "10", "--json")
        self.assertEqual(self.status_file()["step"], "guard")
        self.run_ds("plan", "10")
        self.assertEqual((self.row()["step"], self.status_file()["summary"]),
                         ("worktree", "plan: landed 0/2; building #11; opening the spec worktree"))
        self.run_ds("start", "10", "11")
        self.run_ds("plan", "10")
        self.assertEqual(self.status_file()["step"], "build")

    def test_open_reads_the_inbox_once_the_branch_exists(self):
        self.note()
        out = self.run_ds("open", "10")
        self.assertEqual(out.returncode, 5)
        self.assertIn("## main advanced: #5", out.stdout)
        self.assertEqual(self.status_file()["step"], "preview")
        self.assertEqual(self.run_ds("open", "10").returncode, 0)

    def test_preview(self):
        out = self.run_ds("preview", "10", "--sequential")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(out.stdout.startswith(f"base: main\nspec branch: agent/local-spec-10-export\nworktree root: "
                                              f"{self.repo / '.claude' / 'worktrees'}\nmode: sequential\n"
                                              f"ceiling: none\n\nspec #10 Export reports\n"), out.stdout)
        self.assertTrue(self.comments(10)[0].startswith("<!-- implement-spec -->"))
        self.assertEqual((self.row()["step"], self.row()["state"]), ("explore", "running"))

    def test_dry_run_pauses_at_preview(self):
        self.run_ds("preview", "10", "--dry-run")
        r = self.row()
        self.assertEqual((r["attention"], r["step"]), ("PAUSE", "preview"))
        self.assertEqual(self.status_file()["next"], "/drive-spec 10")

    def test_preview_reads_the_inbox_first(self):
        self.note()
        self.assertEqual(self.run_ds("preview", "10").returncode, 5)
        self.assertEqual(self.comments(10), [])

    def test_explored_needs_every_note_written_this_run(self):
        self.run_ds("gate", "10", GATE)
        (self.notes() / "issue-11.md").write_text("serializer\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("no issue-12.md, conflicts.md, coverage.md, questions.md", out.stderr)
        (self.notes() / "issue-12.md").write_text("route\n")
        self.write_explore(coverage="- Export to CSV → #11\n- Route at /export → #12\n")
        os.utime(self.notes() / "conflicts.md", (0, 0))
        self.assertIn("conflicts.md in", self.run_ds("explored", "10").stderr)
        (self.notes() / "conflicts.md").write_text("")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((self.row()["step"], self.status_file()["next"]), ("build", "drive-spec frontier"))

    def write_explore(self, coverage, questions="", conflicts=""):
        for name in ("issue-11.md", "issue-12.md"):
            if not (self.notes() / name).exists():
                (self.notes() / name).write_text("n\n")
        (self.notes() / "coverage.md").write_text(coverage)
        (self.notes() / "questions.md").write_text(questions)
        (self.notes() / "conflicts.md").write_text(conflicts)

    def test_explored_refuses_an_unmapped_requirement(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export to CSV → #11\n- Stays up when the database is down → unmapped\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("no slice owns: Stays up when the database is down", out.stderr)
        self.write_explore("- Export to CSV → #11\n- Stays up when the database is down -> #12\n"
                           "- A UI → out of scope: Showing the version anywhere new in the UI\n")
        self.assertEqual(self.run_ds("explored", "10").returncode, 0)

    def test_explored_reads_past_a_prose_line_in_coverage(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("# Coverage\n\nTwo requirements, both mapped.\n\n- Export → #11\n- Route → #12\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_resumed_run_keeps_notes_when_only_the_base_moved(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export → #11\n- Route → #12\n")
        self.assertEqual(self.run_ds("explored", "10").returncode, 0)
        self.run_ds("gate", "10", GATE)
        for name in ("conflicts.md", "coverage.md", "questions.md"):
            os.utime(self.notes() / name, (0, 0))
        out = self.run_ds("explore", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("notes still match the spec and its open slices", out.stdout)
        self.assertEqual(self.run_ds("explored", "10").returncode, 0)
        self.edit_state(lambda st: st["issues"]["12"].update(body=st["issues"]["12"]["body"] + "\nAlso JSON.\n"))
        self.run_ds("gate", "10", GATE)
        out = self.run_ds("explore", "10")
        self.assertNotIn("notes still match", out.stdout)
        self.assertIn("predate this run", self.run_ds("explored", "10").stderr)

    def test_explored_refuses_malformed_or_foreign_coverage(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export to CSV\n")
        self.assertIn("fit no form", self.run_ds("explored", "10").stderr)
        self.write_explore("- Export to CSV → #99\n")
        self.assertIn("names #99, not slices of #10", self.run_ds("explored", "10").stderr)

    def defer_12(self):
        self.edit_state(lambda st: st["issues"]["12"].update(labels=st["issues"]["12"].get("labels", [])
                                                              + ["agent:deferred"]))
        self.run_ds("gate", "10", GATE)

    def test_explored_reads_a_deferred_slice_set_aside(self):
        self.defer_12()
        self.write_explore("- Export → #11\n"
                           "- Route → out of scope: deferred #12 to its own PR (Q2)\n"
                           "- Import → #11 (window) and #12 (deferred: door side)\n"
                           "- Sync → #12 (out of scope: ships alone)\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_explored_refuses_a_deferred_slice_as_an_owner(self):
        self.defer_12()
        self.write_explore("- Export → #11\n- Import → #11 (window) and #12 (door)\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("maps requirements to #12, deferred out of this run", out.stderr)

    def test_explored_reads_notes_inner_arrows_and_every_slice(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export to CSV → #11 (the slice keeps the existing count)\n"
                           "- Download: blob → object URL → #12\n"
                           "- No schema change → every slice\n"
                           "- Replying on #3010 → out of scope: \"Replying on acme/app#3010.\"\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.run_ds("start", "10", "11")
        self.assertIn("build every requirement it maps to #11", (self.notes() / "brief-11.md").read_text())

    def test_explored_reads_a_note_per_slice_and_work_done_on_base(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Sign-in and password pages → #12 (passwords) and #11 (sessions)\n"
                           "- A prototype record → done on base: docs/dev/prototypes/export.md\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.run_ds("start", "10", "11")
        self.assertIn("build every requirement it maps to #11", (self.notes() / "brief-11.md").read_text())

    def test_explored_reads_an_issue_cited_in_a_note_as_the_note(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export → #11 (extends #9's export)\n"
                           "- Import → #12 (reuses #11's parser)\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.run_ds("start", "10", "11")
        self.assertNotIn("Import", (self.notes() / "brief-11.md").read_text())

    def test_explored_waits_for_the_operator_questions(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export → #11\n", questions="- Q1: Public or sign-in? Recommend public.\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("Q1: Public or sign-in?", out.stderr)
        self.assertIn("--ref Q1", out.stderr)
        self.assertEqual(self.run_ds("ask", "10", "Public?", "--ref", "Q7").returncode, 2)
        self.assertEqual(self.run_ds("ask", "10", "Public or sign-in?", "--ref", "Q1").returncode, 0)
        self.run_ds("answered", "10", "public")
        self.assertIn("- [Q1] Public or sign-in?", (self.notes() / "decisions.md").read_text())
        self.assertEqual(self.run_ds("explored", "10").returncode, 0)

    def test_explore_writes_the_brief(self):
        self.run_ds("gate", "10", GATE)
        (self.notes() / "issue-11.md").write_text("n\n")
        out = self.run_ds("explore", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        text = (self.notes() / "brief-explore.md").read_text()
        self.assertIn("Open slices: #11, #12", text)
        self.assertIn("(issue-12.md)", text)
        self.assertIn(f"Worktree: {self.spec_wt}", text)

    def test_implementer_brief_carries_the_requirements_its_slice_owns(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export to CSV → #11\n")
        self.run_ds("start", "10", "11")
        self.assertIn("build every requirement it maps to #11", (self.notes() / "brief-11.md").read_text())

    def test_explored_halts_on_conflicts(self):
        self.run_ds("gate", "10", GATE)
        for name in ("issue-11.md", "issue-12.md"):
            (self.notes() / name).write_text("n\n")
        self.write_explore("- Export → #11\n", conflicts="- #11 says CSV; #12 says JSON\n")
        self.assertEqual(self.run_ds("explored", "10").returncode, 3)
        self.assertTrue(self.comments(10)[0].startswith("drive-spec halted before building"))
        r = self.row()
        self.assertEqual((r["attention"], r["step"]), ("HALT", "explore"))

    def test_a_conflicts_halt_posts_the_open_questions_too(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export → #11\n", questions="- Q1: Public or sign-in? Recommend public.\n",
                           conflicts="- #11 says CSV; #12 says JSON\n  Recommend: CSV, as the spec names it.\n")
        self.assertEqual(self.run_ds("explored", "10").returncode, 3)
        body = self.comments(10)[0]
        self.assertIn("Recommend: CSV, as the spec names it.", body)
        self.assertIn("- Q1: Public or sign-in? Recommend public.", body)

    def test_explored_check_holds_the_notes_to_their_form_and_posts_nothing(self):
        self.run_ds("gate", "10", GATE)
        self.write_explore("- Export → #11 and #12, both\n- Route → unmapped\n",
                           questions="- Q1: Public or sign-in?\n")
        out = self.run_ds("explored", "10", "--check")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("coverage.md lines fit no form", out.stderr)
        self.write_explore("- Export → #11\n- Route → unmapped\n", questions="- Q1: Public or sign-in?\n",
                           conflicts="- #11 says CSV; #12 says JSON\n")
        self.assertIn("no `Recommend:` line", self.run_ds("explored", "10", "--check").stderr)
        self.write_explore("- Export → #11\n- Route → unmapped\n", questions="- Q1: Public or sign-in?\n",
                           conflicts="- #11 says CSV; #12 says JSON\n  Recommend: CSV.\n")
        out = self.run_ds("explored", "10", "--check")
        self.assertEqual((out.returncode, out.stdout), (0, "the notes fit EXPLORER.md\n"), out.stderr)
        self.assertEqual(self.comments(10), [])
        self.assertFalse((self.notes() / "explored.json").exists())

    def test_explored_reads_a_conflicts_file_naming_no_issue_as_none(self):
        self.run_ds("gate", "10", GATE)
        for name in ("issue-11.md", "issue-12.md"):
            (self.notes() / name).write_text("n\n")
        self.write_explore("- Export → #11\n- Route → #12\n", conflicts="None. The slices build in order.\n")
        out = self.run_ds("explored", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("no conflicts", out.stdout)

    def checked(self, head):
        changed = self.git(self.spec_wt, "diff", "--name-only", "--diff-filter=d", f"origin/main...{head}").split()
        return {"AGENTS.md": changed}

    def round_(self, k, *findings, **extra):
        meta = json.loads((self.notes() / "review" / f"round-{k}.meta.json").read_text())
        (self.notes() / "review" / f"round-{k}.json").write_text(
            json.dumps({"head": meta["head"], "findings": list(findings), "checked": self.checked(meta["head"]),
                        **extra}))

    RULE = {"kind": "rule", "rule": "spec #10: Export to CSV", "path": "README", "line": 1,
            "finding": "No CSV export."}
    CALL = {"kind": "judgement", "path": "README", "line": 1, "finding": "Rename ExportJob.",
            "recommend": "Keep the name."}

    def test_review_rounds_run_to_clean(self):
        self.run_ds("gate", "10", GATE)
        self.assertIn("not every slice is closed", self.run_ds("review", "10").stderr)
        self.close_all()
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        brief = (self.notes() / "review" / "round-1.brief.md").read_text()
        self.assertIn("This is round 1.", brief)
        self.assertIn(str(self.notes() / "review" / "round-1.json"), brief)
        self.assertEqual(self.status_file()["summary"][:14], "review round 1")
        self.assertIn("round 1 waits for its reviewer", self.run_ds("review", "10").stdout)
        self.assertIn("no finished review round", self.run_ds("reviewed", "10").stderr)
        self.round_(1, self.RULE, self.CALL)
        out = self.run_ds("review", "10")
        self.assertIn("round 1 raised 1 finding(s) to fix and 1 judgement call(s)", out.stdout)
        fix = (self.notes() / "review" / "round-1.fix.md").read_text()
        self.assertIn("1. `README:1`: No CSV export.\n   Rule: spec #10: Export to CSV", fix)
        self.assertNotIn("Rename ExportJob", fix)
        self.assertIn("not a clean review", self.run_ds("reviewed", "10").stderr)
        self.commit(self.spec_wt, "export.csv", "x\n", "Export to CSV")
        before = self.origin_sha("agent/local-spec-10-export")
        counted = len(Path(self.counter).read_text().splitlines()) if Path(self.counter).exists() else 0
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("pushed ", out.stdout)
        self.assertEqual(self.origin_sha("agent/local-spec-10-export"), before)
        self.assertIn(str(self.notes() / "review" / "round-1.json"),
                      (self.notes() / "review" / "round-2.brief.md").read_text())
        round_1 = json.loads((self.notes() / "review" / "round-1.meta.json").read_text())["head"]
        self.assertIn(f"diff {round_1}..{self.git(self.spec_wt, 'rev-parse', 'HEAD')}`: the earlier rounds reviewed",
                      (self.notes() / "review" / "round-2.brief.md").read_text())
        self.assertNotIn("review only what changed since", (self.notes() / "review" / "round-1.brief.md").read_text())
        head = self.git(self.spec_wt, "rev-parse", "HEAD")
        self.assertIn(f"--diff-filter=d {round_1}..{head}`", (self.notes() / "review" / "round-2.brief.md").read_text())
        self.round_(2, self.CALL, checked={"AGENTS.md": []})
        self.assertIn("checked: export.csv is in the change", self.run_ds("review", "10").stderr)
        self.round_(2, self.CALL, checked={"AGENTS.md": ["export.csv"]})
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("review clean at round 2, but", out.stderr)
        self.assertIn("has no green gate verdict", out.stderr)
        self.run_ds("verify", "10", str(self.spec_wt))
        self.assertEqual(len(Path(self.counter).read_text().splitlines()) - counted, 1)
        out = self.run_ds("review", "10")
        self.assertIn("pushed ", out.stdout)
        self.assertIn("review clean at round 2", out.stdout)
        self.assertEqual(self.origin_sha("agent/local-spec-10-export"), self.git(self.spec_wt, "rev-parse", "HEAD"))
        out = self.run_ds("reviewed", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        r = self.row()
        self.assertEqual((r["step"], r["pr_url"]), ("confirm", "https://github.com/acme/app/pull/101"))
        self.assertTrue(self.status_file()["summary"].startswith("review left 1 finding(s) open after 2 round(s)"))
        self.assertEqual(self.run_ds("confirm", "10").returncode, 0)
        self.assertTrue(self.gh_state()["pulls"][1]["body"].endswith(
            "\n\nLeft from review:\n- `README:1`: Rename ExportJob. Recommend: Keep the name."))

    def test_the_reviewer_reads_base_rules_and_sees_what_judges_the_change(self):
        self.run_ds("gate", "10", GATE + " && test -n gate.sh")
        self.close_all()
        self.commit(self.spec_wt, "gate.sh", "true\n", "Loosen the gate")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.assertEqual(self.run_ds("review", "10").returncode, 0)
        brief = (self.notes() / "review" / "round-1.brief.md").read_text()
        self.assertIn("show origin/main:FILE`, never the branch's copy", brief)
        self.assertIn("The branch also changes what judges it: gate.sh (a gate file, changed).", brief)

    PRE = {"kind": "pre-existing", "path": "README", "line": 1, "finding": "The greeting drops its newline.",
           "fails": "cat README shows no trailing newline, on main as here."}

    def test_a_pre_existing_bug_goes_to_the_left_list_never_the_fixer(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        brief = (self.notes() / "review" / "round-1.brief.md").read_text()
        self.assertIn("**pre-existing**", brief)
        self.assertNotIn("REVIEW.md", brief)
        self.round_(1, self.PRE)
        out = self.run_ds("review", "10")
        self.assertIn("review clean at round 1", out.stdout)
        self.assertEqual(self.run_ds("reviewed", "10").returncode, 0)
        self.assertEqual((self.notes() / "left.md").read_text(),
                         "- `README:1`: The greeting drops its newline. Pre-existing on main: cat README shows no "
                         "trailing newline, on main as here.\n")

    def test_a_pre_existing_bug_names_a_file_base_has(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.commit(self.spec_wt, "export.csv", "x\n", "Export to CSV")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, dict(self.PRE, path="export.csv"), dict(self.PRE, fails=""))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("finding 1: a pre-existing finding names no file base has", out.stderr)
        self.assertIn("finding 2: a pre-existing finding says not how it fails", out.stderr)

    def test_the_review_checklist_comes_from_base_and_its_triggered_items_are_named(self):
        work = self.tmp / "checklist"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, "REVIEW.md", "# Review\n\n## Old exports load\nTrigger: the export format changes.\n"
                    "Check: an export written before still loads.\nWhy: #3\n", "Add the review checklist")
        self.git(work, "push", "-q", "origin", "main")
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        brief = (self.notes() / "review" / "round-1.brief.md").read_text()
        self.assertIn("Then the repo's checklist, `REVIEW.md` on base", brief)
        self.assertIn("top-level `triggered` list", brief)
        self.round_(1)
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("no `triggered` list", out.stderr)
        self.round_(1, triggered=["Old reports load"])
        self.assertIn("'Old reports load' is no REVIEW.md item", self.run_ds("review", "10").stderr)
        self.round_(1, dict(self.RULE, rule="REVIEW.md: Old exports load: an export written before still loads."),
                    triggered=["Old exports load"])
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("round 1 raised 1 finding(s) to fix", out.stdout)

    def test_the_left_list_holds_only_the_last_rounds_judgement_calls(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        self.round_(1, self.RULE, self.CALL)
        self.run_ds("review", "10")
        self.commit(self.spec_wt, "export.csv", "x\n", "Export to CSV")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(2)
        self.assertIn("review clean at round 2", self.run_ds("review", "10").stdout)
        out = self.run_ds("reviewed", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.status_file()["summary"].startswith("review clean after 2 round(s)"))
        self.assertFalse((self.notes() / "left.md").exists())

    def diverge(self, base_only):
        work = self.tmp / "outside"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, "base.txt", "x\n", "Advance main")
        self.git(work, "push", "-q", "origin", "main")
        self.git(work, "switch", "-q", "agent/local-spec-10-export")
        self.git(work, "merge", "-q", "--no-edit", "main")
        if not base_only:
            self.commit(work, "outside.txt", "x\n", "Commit outside the run")
        self.git(work, "push", "-q", "origin", "agent/local-spec-10-export")
        self.commit(self.spec_wt, "export.csv", "x\n", "Export to CSV")
        self.run_ds("verify", "10", str(self.spec_wt))

    def test_review_merges_a_spec_branch_that_origin_advanced_only_by_base_merges(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.diverge(base_only=True)
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("merged the base merges on origin/agent/local-spec-10-export", out.stdout)
        self.assertIn("drive-spec verify 10", out.stderr)
        self.assertTrue((self.spec_wt / "base.txt").is_file())
        self.run_ds("verify", "10", str(self.spec_wt))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("pushed ", out.stdout)

    def test_review_refuses_a_spec_branch_with_outside_commits(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.diverge(base_only=False)
        self.assertIn("have diverged", self.run_ds("review", "10").stderr)

    def advance_main(self, name, text):
        work = self.tmp / f"main-{name}"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, name, text, f"Add {name} on main")
        self.git(work, "push", "-q", "origin", "main")

    def test_a_clean_round_takes_base_before_the_gate_and_reviewed_accepts_the_merge(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        self.round_(1, self.CALL)
        self.advance_main("base.txt", "x\n")
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("merged origin/main into agent/local-spec-10-export and pushed", out.stdout)
        self.assertIn("has no green gate verdict", out.stderr)
        self.assertTrue((self.spec_wt / "base.txt").is_file())
        self.assertEqual(self.origin_sha("agent/local-spec-10-export"), self.git(self.spec_wt, "rev-parse", "HEAD"))
        self.run_ds("verify", "10", str(self.spec_wt))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("origin/main", out.stdout)
        self.assertIn("review clean at round 1", out.stdout)
        out = self.run_ds("reviewed", "10")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_clean_round_takes_base_once_however_far_base_moves(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        self.round_(1)
        self.advance_main("base.txt", "x\n")
        self.assertIn("merged origin/main", self.run_ds("review", "10").stdout)
        self.advance_main("later.txt", "x\n")
        self.run_ds("verify", "10", str(self.spec_wt))
        runs = self.gate_runs()
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("review clean at round 1", out.stdout)
        self.assertNotIn("origin/main", out.stdout)
        self.assertFalse((self.spec_wt / "later.txt").exists())
        self.assertIn("review clean at round 1", self.run_ds("review", "10").stdout)
        self.assertEqual(self.gate_runs(), runs)
        self.assertEqual(self.run_ds("reviewed", "10").returncode, 0)

    def test_reviewed_drops_a_judgement_call_decisions_md_settles(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        other = dict(self.CALL, path="a.txt", finding="Split the serializer.")
        self.round_(1, self.CALL, other)
        (self.notes() / "decisions.md").write_text("- Keep ExportJob in README?\n  Answer: keep it.\n")
        self.assertIn("review clean at round 1", self.run_ds("review", "10").stdout)
        out = self.run_ds("reviewed", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("dropped 1 judgement call(s) decisions.md settles: `README:1`", out.stdout)
        left = (self.notes() / "left.md").read_text()
        self.assertNotIn("Rename ExportJob", left)
        self.assertIn("Split the serializer", left)

    def test_the_reviewer_brief_names_each_base_adr_the_branch_amends(self):
        self.run_ds("gate", "10", GATE)
        adr = "# 0001\n\n## Decision\n\nOne row.\n"
        work = self.tmp / "main-adr"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        (work / "docs" / "adr").mkdir(parents=True)
        self.commit(work, "docs/adr/0001-one-row.md", adr, "Record ADR 0001")
        self.git(work, "push", "-q", "origin", "main")
        self.close_all()
        self.git(self.spec_wt, "merge", "-q", "--no-edit", "origin/main")
        self.commit(self.spec_wt, "docs/adr/0001-one-row.md", adr.replace("One row.", "Two rows."), "Fold to two rows")
        self.run_ds("verify", "10", str(self.spec_wt))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        brief = (self.notes() / "review" / "round-1.brief.md").read_text()
        self.assertIn("The branch amends ADRs base already has: `docs/adr/0001-one-row.md`. Check each against "
                      f"base's text, `git -C {self.spec_wt} show origin/main:FILE`", brief)

    def test_a_clean_round_whose_base_conflicts_goes_to_a_merger(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.commit(self.spec_wt, "export.csv", "mine\n", "Export to CSV")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1)
        self.advance_main("export.csv", "theirs\n")
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("conflicts with agent/local-spec-10-export in export.csv: a merger subagent", out.stderr)
        self.assertEqual((self.spec_wt / "export.csv").read_text(), "mine\n")

    def test_reviewed_refuses_a_head_with_new_commits_besides_base_merges(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        self.round_(1)
        self.assertIn("review clean at round 1", self.run_ds("review", "10").stdout)
        self.commit(self.spec_wt, "late.txt", "x\n", "Add a late change")
        self.git(self.spec_wt, "push", "-q", "origin", "HEAD:agent/local-spec-10-export")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.assertIn("is not a clean review", self.run_ds("reviewed", "10").stderr)

    def test_the_fixer_brief_sets_the_cited_criterion_beside_its_finding(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        bug = {"kind": "bug", "path": "README", "line": 1, "finding": "The export ignores the filter.",
               "fails": "Pick a filter, export twice: the second export holds every row.",
               "criterion": "#11: The export holds only the filtered rows."}
        self.round_(1, bug, self.RULE)
        self.assertEqual(self.run_ds("review", "10").returncode, 0)
        fix = (self.notes() / "review" / "round-1.fix.md").read_text()
        self.assertIn("   Fails: Pick a filter, export twice: the second export holds every row.\n"
                      "   Criterion: #11: The export holds only the filtered rows.", fix)
        self.assertIn("1. `README:1`", fix)
        self.assertNotIn("Criterion: spec #10", fix)
        self.assertIn("each played twice in a row", fix)

    def test_review_reattaches_a_detached_spec_branch_before_pushing(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        self.round_(1, self.RULE)
        self.run_ds("review", "10")
        self.git(self.spec_wt, "checkout", "-q", "--detach")
        self.commit(self.spec_wt, "export.csv", "x\n", "Export to CSV")
        self.run_ds("verify", "10", str(self.spec_wt))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("reattached agent/local-spec-10-export", out.stdout)
        self.assertEqual(self.git(self.spec_wt, "branch", "--show-current"), "agent/local-spec-10-export")
        self.assertEqual(self.origin_sha("agent/local-spec-10-export"), self.git(self.spec_wt, "rev-parse", "HEAD"))

    def test_a_finding_quoting_angle_brackets_reaches_the_fixer(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        self.round_(1, dict(self.RULE, finding="The filename is still hours-<start>-<end>.csv."))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("hours-<start>-<end>.csv", (self.notes() / "review" / "round-1.fix.md").read_text())

    def test_a_bug_finding_goes_to_the_fixer_and_blocks_reviewed(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, {"kind": "bug", "path": "README", "line": 1, "finding": "An invalid submit shows no error.",
                        "fails": "Submit a start after the end: the sheet re-renders with no message."})
        out = self.run_ds("review", "10")
        self.assertIn("round 1 raised 1 finding(s) to fix and 0 judgement call(s)", out.stdout)
        self.assertIn("1. `README:1`: An invalid submit shows no error.\n   Fails: Submit a start after the end",
                      (self.notes() / "review" / "round-1.fix.md").read_text())
        self.assertIn("not a clean review", self.run_ds("reviewed", "10").stderr)

    def test_a_round_that_does_not_fit_is_sent_back(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, {"kind": "rule", "rule": "be tidy", "finding": "Untidy."},
                    {"kind": "rule", "rule": "NOPE.md: x", "finding": "y"},
                    {"kind": "judgement", "path": "gone.rb", "finding": "z"}, {"kind": "nit", "finding": "w"},
                    {"kind": "bug", "finding": "Breaks."})
        err = self.run_ds("review", "10").stderr
        for fault in ("finding 1: a rule finding quotes no rule", "finding 2: NOPE.md is no file",
                      "finding 3: no file gone.rb", "finding 4: kind is not rule, bug, pre-existing or judgement",
                      "finding 5: a bug finding says not how it fails",
                      "finding 3: a judgement call recommends nothing"):
            self.assertIn(fault, err)

    def test_an_earlier_round_is_not_sent_back(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, self.RULE)
        self.run_ds("review", "10")
        self.commit(self.spec_wt, "export.csv", "x\n", "Export to CSV")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(2, self.RULE)
        self.run_ds("review", "10")
        self.commit(self.spec_wt, "fix-2.txt", "x\n", "Fix round 2")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.round_(1, self.RULE, {"kind": "judgement", "path": "README", "line": 1, "finding": "Rename it."})
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.notes() / "review" / "round-3.brief.md").exists())

    def test_a_round_is_read_against_the_head_it_reviewed(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.commit(self.spec_wt, "old.rb", "x\n", "Add old")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, {"kind": "rule", "rule": "old.rb: x", "path": "old.rb", "line": 1, "finding": "Rename old.rb."})
        self.run_ds("review", "10")
        self.git(self.spec_wt, "mv", "old.rb", "new.rb")
        self.git(self.spec_wt, "commit", "-qm", "Rename old.rb")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.assertNotIn("no file old.rb", self.run_ds("review", "10").stderr)

    def test_rounds_past_the_cap_wait_for_the_operator_before_any_fix(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "reviewRounds": 1}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, self.RULE)
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("ask the operator whether to go on", out.stderr)
        self.assertFalse((self.notes() / "review" / "round-1.fix.md").exists())
        self.run_ds("ask", "10", "Round 1 still raised a rule finding; go on?")
        self.run_ds("answered", "10", "go on")
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.notes() / "review" / "round-1.fix.md").exists())
        self.commit(self.spec_wt, "export.csv", "x\n", "Export to CSV")
        self.run_ds("verify", "10", str(self.spec_wt))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.notes() / "review" / "round-2.brief.md").exists())

    def test_an_answered_round_s_fixer_brief_opens_with_the_answer(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "reviewRounds": 1}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, self.RULE)
        self.run_ds("review", "10")
        self.run_ds("ask", "10", "Round 1 still raises the CSV export; go on?")
        self.run_ds("answered", "10", "Go on, but export only the totals:\nno per-row CSV.")
        self.assertEqual(self.run_ds("review", "10").returncode, 0)
        fix = (self.notes() / "review" / "round-1.fix.md").read_text()
        self.assertTrue(fix.startswith("## Operator decision — overrides the findings below\n\n"
                                       "> Round 1 still raises the CSV export; go on?\n\n"
                                       "Go on, but export only the totals:\nno per-row CSV.\n"), fix)
        self.assertIn("You are fixing the findings", fix)
        self.run_ds("review", "10")
        self.assertEqual(fix, (self.notes() / "review" / "round-1.fix.md").read_text())

    def test_an_unanswered_round_s_fixer_brief_opens_with_the_findings_brief(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, self.RULE)
        self.assertEqual(self.run_ds("review", "10").returncode, 0)
        fix = (self.notes() / "review" / "round-1.fix.md").read_text()
        self.assertTrue(fix.startswith("You are fixing the findings"), fix)

    def test_a_round_is_held_to_base_as_its_brief_found_it(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        work = self.tmp / "late-checklist"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.commit(work, "REVIEW.md", "# Review\n\n## Late item\nTrigger: any.\nCheck: x.\nWhy: y\n", "Add a checklist")
        self.git(work, "push", "-q", "origin", "main")
        self.round_(1, self.RULE)
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("round 1 raised 1 finding(s) to fix", out.stdout)

    def test_an_answer_holds_for_a_round_amended_after_it(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "reviewRounds": 1}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, self.RULE)
        self.assertEqual(self.run_ds("review", "10").returncode, 2)
        self.run_ds("ask", "10", "Round 1 still raised a rule finding; go on?")
        self.run_ds("answered", "10", "go on")
        self.round_(1, self.RULE, self.CALL)
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.notes() / "review" / "round-1.fix.md").exists())

    def test_an_adr_numbered_as_one_base_took_meanwhile_refuses_review(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        (self.spec_wt / "docs" / "adr").mkdir(parents=True)
        self.commit(self.spec_wt, "docs/adr/0002-export.md", "# Export\n", "Record the export ADR")
        self.run_ds("verify", "10", str(self.spec_wt))
        work = self.tmp / "adr"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        (work / "docs" / "adr").mkdir(parents=True)
        self.commit(work, "docs/adr/0002-billing.md", "# Billing\n", "Record the billing ADR")
        self.git(work, "push", "-q", "origin", "main")
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("docs/adr/0002-export.md takes number 0002, which origin/main gave docs/adr/0002-billing.md; "
                      "renumber it to 0003", out.stderr)
        self.git(self.spec_wt, "mv", "docs/adr/0002-export.md", "docs/adr/0003-export.md")
        self.git(self.spec_wt, "commit", "-qm", "Renumber the export ADR")
        self.assertEqual(self.run_ds("review", "10").returncode, 0)

    def test_check_holds_the_last_round_to_its_form_and_changes_nothing(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.assertEqual(self.run_ds("review", "10", "--check").returncode, 2)
        self.run_ds("review", "10")
        self.assertIn("review 10 --check`", (self.notes() / "review" / "round-1.brief.md").read_text())
        self.round_(1, {"kind": "bug", "finding": "Breaks."})
        out = self.run_ds("review", "10", "--check")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("finding 1: a bug finding says not how it fails", out.stderr)
        self.round_(1, self.RULE, self.CALL)
        out = self.run_ds("review", "10", "--check")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "round 1 fits REVIEWER.md: rule 1, bug 0, pre-existing 0, judgement 1\n")
        self.assertFalse((self.notes() / "review" / "round-1.fix.md").exists())

    def test_rounds_past_the_cap_go_on_while_each_raises_new_findings(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "reviewRounds": 2}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        other = dict(self.RULE, rule="spec #10: A total row", finding="The total row is missing.")

        def fixed_round(k, *findings):
            self.run_ds("review", "10")
            self.round_(k, *findings)
            out = self.run_ds("review", "10")
            if out.returncode:
                return out
            self.commit(self.spec_wt, f"fix-{k}.txt", "x\n", f"Fix round {k}")
            self.run_ds("verify", "10", str(self.spec_wt))
            return self.run_ds("review", "10")

        self.assertEqual(fixed_round(1, self.RULE).returncode, 0)
        out = fixed_round(2, other)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.notes() / "review" / "round-3.brief.md").exists())
        out = fixed_round(3, dict(other, line=2, finding="Still no total row."))
        self.assertEqual(out.returncode, 2)
        self.assertIn("round 3 raised again what round 2 did: `README:2`", out.stderr)
        self.assertFalse((self.notes() / "review" / "round-3.fix.md").exists())

    def test_rounds_stop_at_twice_the_cap_however_new_their_findings(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "reviewRounds": 1}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, self.RULE)
        self.run_ds("ask", "10", "Go on?")
        self.run_ds("answered", "10", "go on")
        self.run_ds("review", "10")
        self.commit(self.spec_wt, "fix-1.txt", "x\n", "Fix round 1")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(2, dict(self.RULE, rule="spec #10: A total row"))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2)
        self.assertIn("2 review rounds", out.stderr)

    TEST = {"kind": "bug", "path": "test/export_test.rb", "line": 1, "finding": "The test cannot fail.",
            "fails": "Delete the export: the test still passes."}
    DOC = {"kind": "rule", "rule": "spec #10: Export to CSV", "path": "docs/export.md", "line": 1,
           "finding": "The doc names no date."}

    def leftover_files(self):
        (self.spec_wt / "test").mkdir(exist_ok=True)
        (self.spec_wt / "docs").mkdir(exist_ok=True)
        self.commit(self.spec_wt, "test/export_test.rb", "x\n", "Add the export test")
        self.commit(self.spec_wt, "docs/export.md", "x\n", "Add the export doc")

    def fixed_round(self, k, *findings):
        self.run_ds("review", "10")
        self.round_(k, *findings)
        out = self.run_ds("review", "10")
        if out.returncode:
            return out
        self.commit(self.spec_wt, f"fix-{k}.txt", "x\n", f"Fix round {k}")
        self.run_ds("verify", "10", str(self.spec_wt))
        return out

    def test_a_repeated_test_or_doc_finding_goes_to_the_fixer_and_only_product_code_stops(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "reviewRounds": 3}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.leftover_files()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.assertEqual(self.fixed_round(1, self.RULE).returncode, 0)
        self.assertEqual(self.fixed_round(2, self.TEST, self.DOC).returncode, 0)
        out = self.fixed_round(3, self.TEST, self.DOC)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("round 3 raised 2 finding(s) to fix", out.stdout)
        out = self.fixed_round(4, self.TEST, self.RULE)
        self.assertEqual(out.returncode, 0, out.stderr)
        out = self.fixed_round(5, self.TEST, self.RULE)
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("round 5 raised again what round 4 did: `README:1`; its fixes did not hold", out.stderr)
        self.assertNotIn("test/export_test.rb", out.stderr)
        self.assertFalse((self.notes() / "review" / "round-5.fix.md").exists())

    def test_test_or_doc_leftovers_past_the_ceiling_go_under_left_from_review(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": GATE, "reviewRounds": 1}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.leftover_files()
        self.run_ds("verify", "10", str(self.spec_wt))
        self.assertEqual(self.fixed_round(1, self.TEST).returncode, 0)
        self.assertEqual(self.fixed_round(2, self.TEST, self.DOC).returncode, 0)
        self.run_ds("review", "10")
        self.round_(3, self.DOC, self.CALL)
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("round 3 raised only test or doc findings to fix, after 2 round(s)", out.stdout)
        self.assertIn("review clean at round 3", out.stdout)
        self.assertFalse((self.notes() / "review" / "round-3.fix.md").exists())
        self.assertEqual(self.run_ds("reviewed", "10").returncode, 0)
        self.assertTrue(self.status_file()["summary"].startswith("review left 2 finding(s) open after 3 round(s)"))
        self.assertEqual(self.run_ds("confirm", "10").returncode, 0)
        self.assertTrue(self.gh_state()["pulls"][1]["body"].endswith(
            "\n- `docs/export.md:1`: The doc names no date. Test or doc leftover, unfixed after round 3: "
            "Rule: spec #10: Export to CSV"))

    def test_test_doc_paths_and_rounds_come_from_the_config(self):
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps(
            {"verify": GATE, "reviewRounds": 1, "testDocPaths": ["fix-*.txt"], "testDocRounds": 0}))
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.leftover_files()
        self.commit(self.spec_wt, "fix-0.txt", "x\n", "Add a fixture")
        self.run_ds("verify", "10", str(self.spec_wt))
        self.run_ds("review", "10")
        self.round_(1, self.TEST)
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn("ask the operator whether to go on", out.stderr)
        self.round_(1, dict(self.TEST, path="fix-0.txt"))
        out = self.run_ds("review", "10")
        self.assertIn("round 1 raised only test or doc findings to fix, after 0 round(s)", out.stdout)
        self.assertIn("review clean at round 1", out.stdout)

    def test_a_round_names_the_rule_docs_and_changed_files_it_applied(self):
        work = self.tmp / "rules"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        (work / "docs").mkdir()
        (work / "docs" / "services.md").write_text("Components read `current_user`.\n")
        (work / "docs" / "prototype.md").write_text("A record.\n")
        (work / "GLOSSARY.md").write_text("Terms.\n")
        (work / "CLAUDE.md").write_text("@AGENTS.md\n")
        (work / "AGENTS.md").write_text("# Agents\n\n## Patterns\n\n- [Services](docs/services.md)\n\n"
                                        "## Prototype records\n\n- [One](docs/prototype.md)\n")
        (work / "CODING_STANDARDS.md").write_text("- [`AGENTS.md`](AGENTS.md): the docs under Patterns.\n"
                                                  "- [`GLOSSARY.md`](GLOSSARY.md)\n- [ADRs](docs/adr/)\n")
        for name in ("docs/services.md", "docs/prototype.md", "GLOSSARY.md", "CLAUDE.md", "AGENTS.md",
                     "CODING_STANDARDS.md"):
            self.git(work, "add", name)
        self.git(work, "commit", "-qm", "Add rules")
        self.git(work, "push", "-q", "origin", "main")
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        brief = (self.notes() / "review" / "round-1.brief.md").read_text()
        self.assertIn("`AGENTS.md`, `CLAUDE.md`, `CODING_STANDARDS.md`, `GLOSSARY.md`, `docs/services.md`", brief)
        self.assertNotIn("docs/prototype.md", brief)
        self.assertIn("top-level `checked` map", brief)
        self.round_(1, checked={"AGENTS.md": []})
        err = self.run_ds("review", "10").stderr
        self.assertIn("checked: no entry for docs/services.md", err)
        self.assertIn("checked: a.txt is in the change, under no rule doc", err)
        self.round_(1, checked=dict.fromkeys(["AGENTS.md", "CLAUDE.md", "CODING_STANDARDS.md", "GLOSSARY.md",
                                              "docs/services.md"], ["a.txt"]))
        out = self.run_ds("review", "10")
        self.assertIn("merged origin/main into agent/local-spec-10-export", out.stdout)
        self.run_ds("verify", "10", str(self.spec_wt))
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("review clean at round 1", out.stdout)

    def test_a_round_with_no_checked_map_is_sent_back(self):
        self.run_ds("gate", "10", GATE)
        self.close_all()
        self.run_ds("review", "10")
        meta = json.loads((self.notes() / "review" / "round-1.meta.json").read_text())
        (self.notes() / "review" / "round-1.json").write_text(json.dumps({"head": meta["head"], "findings": []}))
        self.assertIn("no `checked` map", self.run_ds("review", "10").stderr)

    def test_a_merge_commit_with_a_verified_tree_needs_no_gate(self):
        self.run_ds("gate", "10", GATE)
        self.land_11()
        self.edit_state(lambda st: st["issues"]["12"].update(state="closed"))
        runs = self.gate_runs()
        out = self.run_ds("review", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.gate_runs(), runs)

    def test_next_follows_the_status_file(self):
        def nxt():
            return self.run_ds("next", "10").stdout
        self.assertIn("step 1: resolve the run", nxt())
        self.run_ds("gate", "10", GATE)
        self.assertEqual(nxt(), "step: guard\nnext: `drive-spec plan 10`\n")
        self.run_ds("preview", "10")
        self.assertIn("`drive-spec explore 10`", nxt())
        self.run_ds("explore", "10")
        self.assertIn("`drive-spec explored 10` once", nxt())
        self.run_ds("ask", "10", "Public or sign-in?")
        self.assertIn("the operator's answer to: Public or sign-in?", nxt())
        self.run_ds("answered", "10", "public")
        self.close_all()
        self.assertEqual(nxt(), "step: build\nnext: `drive-spec build 10`\n")
        self.run_ds("frontier", "10")
        self.assertEqual(nxt(), "step: review\nnext: `drive-spec review 10`\n")

    def test_next_keeps_the_mode_and_ceiling_preview_was_given(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("preview", "10", "--sequential", "--max", "2")
        self.run_ds("explore", "10")
        self.close_all()
        self.assertEqual(self.run_ds("next", "10").stdout,
                         "step: build\nnext: `drive-spec build 10 --sequential --max 2`\n")

    def test_confirm_and_cleanup_read_the_inbox_first(self):
        self.close_all()
        self.note()
        self.assertEqual(self.run_ds("confirm", "10").returncode, 5)
        self.note()
        self.assertEqual(self.run_ds("cleanup", "10").returncode, 5)
        self.assertTrue(self.spec_wt.exists())



class Heartbeat(DispatcherCase):
    def stale_status(self, **fields):
        subprocess.run([str(SCRIPT.with_name("status.sh")), "10", "step=build", "state=running", "summary=landed 0/2",
                        "next=x", *(f"{k}={v}" for k, v in fields.items())], cwd=self.repo, env=self.env)
        path = self.repo / ".git" / "drive-spec" / "status" / "spec-10.json"
        data = json.loads(path.read_text())
        path.write_text(json.dumps(dict(data, updated_at="2000-01-01T00:00:00Z", session_id="the-run")))

    def test_a_long_gate_keeps_the_run_fresh(self):
        self.stale_status()
        (self.repo / ".claude" / "drive-spec.json").write_text(json.dumps({"verify": "sleep 1.5"}))
        env = dict(self.env, DRIVE_SPEC_HEARTBEAT_SECONDS="0.3", CLAUDE_CODE_SESSION_ID="someone-else")
        out = subprocess.run([str(SCRIPT), "verify", "10", str(self.wt)], cwd=self.repo, env=env, capture_output=True,
                             text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        st = self.status_file()
        self.assertNotEqual(st["updated_at"], "2000-01-01T00:00:00Z")
        self.assertEqual((st["session_id"], st["summary"]), ("the-run", "landed 0/2"))
        self.assertNotEqual(self.row()["attention"], "STALL")

    def test_a_pr_gate_refreshes_the_spec_that_owns_the_pr(self):
        self.stale_status(pr_url="https://github.com/acme/app/pull/101")
        env = dict(self.env, DRIVE_SPEC_HEARTBEAT_SECONDS="0.3")
        out = subprocess.run([str(SCRIPT), "verify", "pr-101", str(self.wt), "--gate", "sleep 1.5"], cwd=self.repo,
                             env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotEqual(self.status_file()["updated_at"], "2000-01-01T00:00:00Z")


class Questions(DispatcherCase):
    def test_ask_waits_and_answered_records_the_decision(self):
        self.run_ds("gate", "10", GATE)
        out = self.run_ds("ask", "10", "Public or sign-in?\n(a) public (b) sign-in. Recommend (a).")
        self.assertEqual(out.returncode, 0, out.stderr)
        r = self.row()
        self.assertEqual((r["attention"], r["step"]), ("ASK", "guard"))
        self.assertEqual(self.status_file()["question"], "Public or sign-in? (a) public (b) sign-in. Recommend (a).")
        out = self.run_ds("answered", "10", "public")
        self.assertEqual(out.returncode, 0, out.stderr)
        st = self.status_file()
        self.assertEqual((st["state"], st["question"], st["summary"]), ("running", None, "operator answered: public"))
        self.assertTrue(self.comments(10)[-1].startswith("Operator decision.\n\n> Public or sign-in?"))
        self.assertTrue(self.comments(10)[-1].endswith("\n\npublic"))
        decisions = self.repo / ".git" / "drive-spec" / "spec-10" / "decisions.md"
        self.assertIn("Answer: public", decisions.read_text())
        long = "Q1 " + "word " * 400 + "Rec: (a)."
        self.run_ds("ask", "10", long)
        self.assertTrue(self.status_file()["question"].endswith("Rec: (a)."))
        self.run_ds("start", "10", "11")
        self.assertIn(f"`{decisions}` holds each answer, and it overrides the issue where they differ. Match",
                      (decisions.parent / "brief-11.md").read_text())

    def test_an_answer_for_a_slice_opens_its_implementer_brief(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("ask", "10", "Does #11 export totals or rows?", "--ref", "#11")
        self.run_ds("answered", "10", "Totals only.")
        self.run_ds("start", "10", "11")
        brief = (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text()
        self.assertTrue(brief.startswith("## Operator decision — overrides the issue and the notes below\n\n"
                                         "> Does #11 export totals or rows?\n\nTotals only.\n"), brief)
        self.assertIn("You are implementing one tracer-bullet", brief)

    def test_an_answer_for_no_slice_leaves_the_implementer_brief_as_it_was(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("ask", "10", "Public or sign-in?")
        self.run_ds("answered", "10", "public")
        self.run_ds("start", "10", "11")
        brief = (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text()
        self.assertTrue(brief.startswith("You are implementing one tracer-bullet"), brief)

    def test_ask_prints_the_question_for_the_operator(self):
        self.run_ds("gate", "10", GATE)
        out = self.run_ds("ask", "10", "Q1: Public or sign-in?\n(a) public (b) sign-in. Recommend (a): no login wall.")
        self.assertTrue(out.stdout.endswith("Q1: Public or sign-in?\n(a) public (b) sign-in. Recommend (a): no login wall.\n"))
        self.assertIn("word for word", out.stdout)

    def test_the_spec_key_comes_from_its_linkback_and_reaches_the_brief(self):
        self.edit_state(lambda st: st["comments"].append({"id": 1, "issue": 10, "body":
            '<!-- linear-linkback -->\n<p><a href="https://linear.app/x/issue/FOL-1936/y">FOL-1936</a></p>'}))
        self.run_ds("gate", "10", GATE)
        self.run_ds("start", "10", "11")
        brief = self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md"
        self.assertIn("The spec's tracker key is FOL-1936", brief.read_text())

    def test_a_second_blocking_ask_is_refused_while_one_waits(self):
        self.run_ds("gate", "10", GATE)
        self.run_ds("ask", "10", "Public or sign-in?")
        out = self.run_ds("ask", "10", "CSV or JSON?")
        self.assertEqual(out.returncode, 2)
        self.assertIn("a question already waits", out.stderr)
        self.assertEqual(self.status_file()["question"], "Public or sign-in?")
        self.assertEqual(self.run_ds("ask", "10", "Also note this.", "--no-block").returncode, 2)
        self.run_ds("answered", "10", "public")
        self.assertEqual(self.run_ds("ask", "10", "CSV or JSON?").returncode, 0)

    def test_a_question_points_at_its_pane_and_open_focuses_it(self):
        calls = self.tmp / "herdr-calls"
        (self.tmp / "bin" / "herdr").write_text(
            '#!/bin/sh\nif [ "$1 $2" = "agent list" ]; then\n'
            f'echo \'{{"result": {{"agents": [{{"pane_id": "p1", "name": "spec-10", "cwd": "{self.repo}", '
            '"agent_status": "idle"}]}}\'\n'
            f'else echo "$@" >> {calls}; echo "{{}}"; fi\n')
        self.run_ds("gate", "10", GATE)
        self.run_ds("ask", "10", "Public or sign-in? Recommend public.")
        out = subprocess.run([str(DISPATCH), "--repo", str(self.repo), "status"], capture_output=True, text=True,
                             env=self.env)
        self.assertIn("10 ASK question waiting in spec-10: dispatch open 10\n", out.stdout)
        self.assertNotIn("Public", out.stdout)
        out = subprocess.run([str(DISPATCH), "--repo", str(self.repo), "open", "10"], capture_output=True, text=True,
                             env=self.env)
        self.assertEqual((out.returncode, out.stdout), (0, "10 opened in p1\n"), out.stderr)
        self.assertEqual(calls.read_text(), "agent focus p1\n")

    def test_answered_needs_an_open_question(self):
        out = self.run_ds("answered", "10", "public")
        self.assertEqual(out.returncode, 2)
        self.assertEqual(self.comments(10), [])

    def test_no_block_goes_on(self):
        self.run_ds("start", "10", "11")
        self.run_ds("ask", "10", "Kept CSV as the format; revisit?", "--no-block")
        st = self.status_file()
        self.assertEqual((st["state"], st["step"], st["question_blocking"]), ("running", "build", False))

    def test_brief_without_decisions_reads_as_before(self):
        self.run_ds("start", "10", "11")
        self.assertIn("explore only past what they cover. Match the repo's",
                      (self.repo / ".git" / "drive-spec" / "spec-10" / "brief-11.md").read_text())


FAST = (Parsing, Refusals, SharedPlan, Order, States, OutsideBlockers, Pick, Mode, Brief, Report, Guarded, PaneRecord,
        Plan, IssueCache, Frontier, Outside, Defer, Land)


def load_tests(loader, tests, pattern):
    """`FAST=1` runs only the classes in `FAST`: plan, slices, blockers, the issue cache and state changes."""
    if not os.environ.get("FAST"):
        return tests
    return unittest.TestSuite(loader.loadTestsFromTestCase(c) for c in FAST)


if __name__ == "__main__":
    unittest.main()
