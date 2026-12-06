import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slices  # noqa: E402

slices.MERGE_RETRY_SECONDS = 0

OWNER = "owner"
BOT = "agent-kit-bot[bot]"
REPO = f"{OWNER}/app"
SLICE_LIST = f"repos/{REPO}/issues?labels=type%3Aslice&state=all&per_page=100"


EPIC_LIST = f"repos/{REPO}/issues?labels=type%3Aepic&state=open&per_page=100"
OLD = "2026-01-01T00:00:00Z"


def slice_issue(number, sid, deps=(), state="open", labels=("type:slice",), epic=10, author=BOT, **extra):
    return {**extra,
        "number": number, "state": state, "user": {"login": author},
        "labels": [{"name": n} for n in labels],
        "body": f"<!-- agent-slice epic={epic} id={sid} deps={','.join(map(str, deps))} -->\nx",
    }


class FakeApi:
    """Records writes. `issues` is the slice issue list; created issues are appended to it."""

    def __init__(self, issues=(), pulls=None, fail=(), epics=(10,), comments=None):
        self.epics = [{"number": n} for n in epics]
        self.comment_list = comments or {}
        self.issues = list(issues)
        self.pulls = pulls or {}
        self.fail = set(fail)
        self.calls = []
        self.ready = []

    def get(self, path):
        if path.startswith(f"repos/{REPO}/issues/"):
            number = int(path.rsplit("/", 1)[1])
            return next(i for i in self.issues if i["number"] == number)
        return self.pulls[path]

    def list(self, path):
        if path == SLICE_LIST:
            return self.issues
        if path == EPIC_LIST:
            return self.epics
        if path.endswith("/comments?per_page=100"):
            return self.comment_list.get(int(path.split("/")[-2]), [])
        if path.startswith(f"repos/{REPO}/pulls?head="):
            return [{"number": 50, "draft": True}]
        raise KeyError(path)

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if (method, path) in self.fail:
            raise slices.GhError("HTTP 409: conflict")
        if method == "POST" and path == f"repos/{REPO}/issues":
            number = 11 + sum(1 for m, p, _ in self.calls if (m, p) == (method, path)) - 1
            self.issues.append({"number": number, "state": "open", "user": {"login": BOT},
                                "labels": [{"name": n} for n in body["labels"]], "body": body["body"]})
            return {"number": number, "id": 1000 + number}
        if method == "PATCH":
            number = int(path.rsplit("/", 1)[1])
            for issue in self.issues:
                if issue["number"] == number:
                    issue["state"] = body["state"]
                    issue["state_reason"] = body.get("state_reason")
        return None

    def pr_ready(self, repo, number):
        self.ready.append(number)

    def labeled_agent(self):
        return [int(p.split("/")[-2]) for m, p, b in self.calls
                if m == "POST" and p.endswith("/labels") and b == {"labels": ["agent"]}]

    def comments(self, number):
        return [b["body"] for m, p, b in self.calls if m == "POST" and p == f"repos/{REPO}/issues/{number}/comments"]


def write(tmp, name, text):
    path = Path(tmp) / name
    path.write_text(text, encoding="utf-8")
    return path


GOOD = [
    {"id": "contract", "title": "Types", "depends_on": [], "body": "Goal"},
    {"id": "api", "title": "API", "depends_on": ["contract"], "body": "<!-- agent-slice epic=1 id=x deps= -->"},
    {"id": "ui", "title": "UI", "depends_on": []},
]


class ValidateTests(unittest.TestCase):
    def test_good_list_normalised(self):
        out = slices.validate(GOOD)
        self.assertEqual([s["id"] for s in out], ["contract", "api", "ui"])
        self.assertEqual(out[2]["body"], "")
        self.assertNotIn("<!-- agent-slice", out[1]["body"])

    def test_rejects(self):
        bad = {
            "not a list": {"id": "a"},
            "empty": [],
            "too many": [{"id": f"s{i}", "title": "t"} for i in range(slices.MAX_SLICES + 1)],
            "unknown key": [{"id": "a", "title": "t", "labels": ["agent"]}],
            "bad id": [{"id": "A B", "title": "t"}],
            "duplicate id": [{"id": "a", "title": "t"}, {"id": "a", "title": "t"}],
            "multiline title": [{"id": "a", "title": "t\nu"}],
            "long title": [{"id": "a", "title": "t" * 200}],
            "forward dep": [{"id": "a", "title": "t", "depends_on": ["b"]}, {"id": "b", "title": "t"}],
            "self dep": [{"id": "a", "title": "t", "depends_on": ["a"]}],
            "long body": [{"id": "a", "title": "t", "body": "x" * (slices.MAX_BODY + 1)}],
        }
        for name, data in bad.items():
            with self.assertRaises(SystemExit, msg=name):
                slices.validate(data)

    def test_rejected_list_explained_on_epic(self):
        api = FakeApi()
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                slices.create(api, REPO, 10, OWNER, BOT, write(d, "s.json", '[{"id": "A B", "title": "t"}]'))
            with self.assertRaises(SystemExit):
                slices.create(api, REPO, 10, OWNER, BOT, write(d, "t.json", "not json"))
        self.assertEqual(len(api.comments(10)), 2)
        self.assertIn("rejected", api.comments(10)[0])
        self.assertFalse(any(p == f"repos/{REPO}/issues" for _, p, _ in api.calls))


class CreateTests(unittest.TestCase):
    def test_creates_marks_and_starts_independent_slices(self):
        api = FakeApi()
        with tempfile.TemporaryDirectory() as d:
            numbers = slices.create(api, REPO, 10, OWNER, BOT, write(d, "s.json", json.dumps(GOOD)))
        self.assertEqual(numbers, [11, 12, 13])
        api_issue = api.issues[1]
        self.assertTrue(api_issue["body"].startswith("<!-- agent-slice epic=10 id=api deps=11 -->\n"))
        self.assertEqual([lbl["name"] for lbl in api_issue["labels"]], ["type:slice", "slice:waiting"])
        self.assertEqual(api.labeled_agent(), [11, 13])
        self.assertIn("#12 `api`: API (after #11)", api.comments(10)[0])

    def test_native_links_added(self):
        api = FakeApi()
        with tempfile.TemporaryDirectory() as d:
            slices.create(api, REPO, 10, OWNER, BOT, write(d, "s.json", json.dumps(GOOD)))
        self.assertIn(("POST", f"repos/{REPO}/issues/12/dependencies/blocked_by", {"issue_id": 1011}), api.calls)
        self.assertIn(("POST", f"repos/{REPO}/issues/10/sub_issues", {"sub_issue_id": 1012}), api.calls)

    def test_native_api_failure_is_tolerated(self):
        api = FakeApi(fail={("POST", f"repos/{REPO}/issues/12/dependencies/blocked_by"),
                            ("POST", f"repos/{REPO}/issues/10/sub_issues")})
        with tempfile.TemporaryDirectory() as d:
            numbers = slices.create(api, REPO, 10, OWNER, BOT, write(d, "s.json", json.dumps(GOOD)))
        self.assertEqual(numbers, [11, 12, 13])
        self.assertEqual(api.labeled_agent(), [11, 13])
        self.assertIn("#12 `api`", api.comments(10)[0])

    def test_no_file_is_a_no_op(self):
        api = FakeApi()
        self.assertEqual(slices.create(api, REPO, 10, OWNER, BOT, Path("missing.json")), [])
        self.assertEqual(api.calls, [])

    def test_refuses_second_breakdown(self):
        api = FakeApi(issues=[slice_issue(11, "contract")])
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                slices.create(api, REPO, 10, OWNER, BOT, write(d, "s.json", json.dumps(GOOD)))
        self.assertEqual(api.calls, [])

    def test_other_epics_and_foreign_issues_ignored(self):
        api = FakeApi(issues=[slice_issue(5, "a", epic=9), slice_issue(6, "b", author="stranger")])
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(len(slices.create(api, REPO, 10, OWNER, BOT, write(d, "s.json", json.dumps(GOOD)))), 3)


class LandTests(unittest.TestCase):
    PULL = {f"repos/{REPO}/pulls/30": {"merged": False, "state": "open", "base": {"ref": "agent/issue-10"}}}

    def land(self, api, status="ready-for-review", pr="30"):
        with tempfile.TemporaryDirectory() as d:
            state = write(d, "state.md", f"## Agent state\n\n**Status:** {status}\n")
            return slices.land(api, REPO, 11, 10, pr, OWNER, BOT, state)

    def test_merges_and_closes_as_completed_without_starting_dependents(self):
        api = FakeApi(issues=[
            slice_issue(11, "contract"),
            slice_issue(12, "api", deps=[11], labels=("type:slice", "slice:waiting")),
        ], pulls=self.PULL)
        self.assertTrue(self.land(api))
        self.assertEqual(api.calls[0][:2], ("PUT", f"repos/{REPO}/pulls/30/merge"))
        self.assertEqual(api.calls[0][2]["merge_method"], "merge")
        self.assertIn(("PATCH", f"repos/{REPO}/issues/11", {"state": "closed", "state_reason": "completed"}),
                      api.calls)
        self.assertEqual(api.labeled_agent(), [])  # the close event runs `chain`
        self.assertEqual(api.ready, [])

    def test_not_landed_unless_ready_for_review(self):
        for status in ("in-progress", "blocked", "waiting-for-owner"):
            api = FakeApi(issues=[slice_issue(11, "contract")], pulls=self.PULL)
            self.assertFalse(self.land(api, status=status))
            self.assertFalse(any(m in ("PUT", "PATCH") for m, _, _ in api.calls))

    def test_stuck_run_is_retried(self):
        api = FakeApi(issues=[slice_issue(11, "contract")], pulls=self.PULL)
        self.assertFalse(self.land(api, status="in-progress"))
        self.assertEqual(api.labeled_agent(), [11])

    def test_no_pr_not_landed(self):
        api = FakeApi()
        self.assertFalse(self.land(api, pr=""))

    def test_wrong_base_refused(self):
        api = FakeApi(pulls={f"repos/{REPO}/pulls/30": {"merged": False, "state": "open", "base": {"ref": "main"}}})
        with self.assertRaises(SystemExit):
            self.land(api)
        self.assertEqual(api.calls, [])

    def test_merge_conflict_reported_and_fails(self):
        api = FakeApi(issues=[slice_issue(11, "contract")], pulls=self.PULL,
                      fail={("PUT", f"repos/{REPO}/pulls/30/merge")})
        with self.assertRaises(SystemExit):
            self.land(api)
        self.assertEqual(sum(1 for m, _, _ in api.calls if m == "PUT"), slices.MERGE_ATTEMPTS)
        self.assertIn("resolve", api.comments(11)[0])
        self.assertFalse(any(m == "PATCH" for m, _, _ in api.calls))

    def test_already_merged_pr_explained(self):
        api = FakeApi(pulls={f"repos/{REPO}/pulls/30": {"merged": True, "state": "closed",
                                                       "base": {"ref": "agent/issue-10"}}})
        self.assertFalse(self.land(api))
        self.assertIn("already merged", api.comments(11)[0])


class RetryTests(unittest.TestCase):
    def test_first_and_second_retry_then_stop(self):
        api = FakeApi(issues=[slice_issue(11, "a")])
        self.assertTrue(slices.retry(api, REPO, 11))
        self.assertIn(("POST", f"repos/{REPO}/issues/11/labels", {"labels": ["agent:retry-1"]}), api.calls)
        api = FakeApi(issues=[slice_issue(11, "a", labels=("type:slice", "agent:retry-1"))])
        self.assertTrue(slices.retry(api, REPO, 11))
        self.assertIn(("POST", f"repos/{REPO}/issues/11/labels", {"labels": ["agent:retry-2"]}), api.calls)
        self.assertEqual(api.labeled_agent(), [11])
        api = FakeApi(issues=[slice_issue(11, "a", labels=("type:slice", "agent:retry-1", "agent:retry-2"))])
        self.assertFalse(slices.retry(api, REPO, 11))
        self.assertEqual(api.calls, [])

    def test_only_slice_issues(self):
        api = FakeApi(issues=[slice_issue(11, "a", labels=())])
        self.assertFalse(slices.retry(api, REPO, 11))
        self.assertEqual(api.calls, [])


WAITING_LABELS = ("type:slice", "slice:waiting")


class ChainTests(unittest.TestCase):
    def closed(self, number, sid, deps=()):
        return slice_issue(number, sid, deps, state="closed", state_reason="completed")

    def test_starts_only_fully_unblocked_dependents(self):
        api = FakeApi(issues=[
            self.closed(11, "contract"),
            slice_issue(12, "api", deps=[11], labels=WAITING_LABELS),
            slice_issue(13, "ui", deps=[11, 14], labels=WAITING_LABELS),
            slice_issue(14, "db"),
        ])
        self.assertEqual(slices.chain(api, REPO, 11, OWNER, BOT), [12])
        self.assertEqual(api.labeled_agent(), [12])
        self.assertEqual(api.ready, [])

    def test_idempotent(self):
        api = FakeApi(issues=[
            self.closed(11, "contract"),
            slice_issue(12, "api", deps=[11], labels=("type:slice", "agent")),  # already started
            slice_issue(13, "ui", deps=[11], labels=WAITING_LABELS, state="closed"),  # closed
        ])
        self.assertEqual(slices.chain(api, REPO, 11, OWNER, BOT), [])
        self.assertEqual(api.labeled_agent(), [])

    def test_claimed_by_another_run_not_started_twice(self):
        api = FakeApi(issues=[self.closed(11, "contract"),
                              slice_issue(12, "api", deps=[11], labels=WAITING_LABELS)],
                      fail={("DELETE", f"repos/{REPO}/issues/12/labels/slice%3Awaiting")})
        self.assertEqual(slices.chain(api, REPO, 11, OWNER, BOT), [])
        self.assertEqual(api.labeled_agent(), [])

    def test_not_planned_blocker_does_not_unblock(self):
        blocker = slice_issue(11, "contract", state="closed", state_reason="not_planned")
        api = FakeApi(issues=[blocker, slice_issue(12, "api", deps=[11], labels=WAITING_LABELS)])
        self.assertEqual(slices.chain(api, REPO, 11, OWNER, BOT), [])

    def test_all_closed_finishes_epic(self):
        api = FakeApi(issues=[self.closed(11, "contract"), self.closed(12, "api", deps=[11])])
        slices.chain(api, REPO, 12, OWNER, BOT)
        self.assertEqual(api.ready, [50])
        self.assertIn("Review the epic PR #50", api.comments(10)[0])

    def test_open_slice_remaining_does_not_finish(self):
        api = FakeApi(issues=[self.closed(11, "contract"), slice_issue(12, "api", deps=[11], labels=("type:slice", "agent"))])
        slices.chain(api, REPO, 11, OWNER, BOT)
        self.assertEqual(api.ready, [])

    def test_ignores_open_or_foreign_issue(self):
        api = FakeApi(issues=[slice_issue(11, "a"), self.closed(12, "b")])
        self.assertEqual(slices.chain(api, REPO, 11, OWNER, BOT), [])
        api = FakeApi(issues=[{**self.closed(12, "b"), "labels": []}])
        self.assertEqual(slices.chain(api, REPO, 12, OWNER, BOT), [])
        self.assertEqual(api.calls, [])


class SweepTests(unittest.TestCase):
    def sweep(self, api):
        return slices.sweep(api, REPO, OWNER, BOT, now=datetime(2026, 6, 1, tzinfo=timezone.utc))

    def test_starts_missed_ready_slice(self):
        api = FakeApi(issues=[
            slice_issue(11, "a", state="closed", state_reason="completed"),
            slice_issue(12, "b", deps=[11], labels=WAITING_LABELS),
            slice_issue(13, "c", deps=[12], labels=WAITING_LABELS),
        ])
        self.assertEqual(self.sweep(api), {"started": [12], "retried": []})
        self.assertEqual(api.labeled_agent(), [12])

    def test_retries_failed_and_stuck_within_cap(self):
        api = FakeApi(issues=[
            slice_issue(11, "a", labels=("type:slice", "agent:failed"), updated_at=OLD),
            slice_issue(12, "b", updated_at=OLD),
            slice_issue(13, "c", labels=("type:slice", "agent:retry-1", "agent:retry-2"), updated_at=OLD),
        ])
        self.assertEqual(self.sweep(api), {"started": [], "retried": [11, 12]})
        self.assertEqual(api.labeled_agent(), [11, 12])

    def test_no_op_when_nothing_to_do(self):
        api = FakeApi(issues=[
            slice_issue(11, "a", labels=("type:slice", "agent")),
            slice_issue(12, "b", labels=("type:slice", "agent:working")),
            slice_issue(13, "c", deps=[11], labels=WAITING_LABELS),
            slice_issue(14, "d", updated_at="2026-05-31T23:59:00Z"),  # touched a minute ago
            slice_issue(15, "e", updated_at=OLD),  # asked the owner a question
        ], comments={15: [{"body": "<!-- agent-state -->\n## Agent state\n\n**Status:** waiting-for-owner\n"}]})
        self.assertEqual(self.sweep(api), {"started": [], "retried": []})
        self.assertEqual(api.calls, [])

    def test_finishes_epic_once(self):
        api = FakeApi(issues=[slice_issue(11, "a", state="closed", state_reason="completed")])
        self.sweep(api)
        self.assertEqual(api.ready, [50])

    def test_skips_epic_without_slices(self):
        api = FakeApi(epics=(10, 20), issues=[slice_issue(11, "a", labels=("type:slice", "agent"))])
        self.assertEqual(self.sweep(api), {"started": [], "retried": []})


if __name__ == "__main__":
    unittest.main()
