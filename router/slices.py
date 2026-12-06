#!/usr/bin/env python3
"""Epic slices. Run by workflow steps with the App token, never by the agent.

  slices.py create   after an epic run: turn .agent-out/slices.json into slice issues and
                     start the ones without dependencies (label `agent`).
  slices.py land     after a slice run that ended `ready-for-review`: merge the slice PR into
                     the epic branch and close the slice issue as completed (with the App token,
                     so the close event reaches `chain`). A run that ends without landing
                     (in-progress/blocked) is retried.
  slices.py chain    on a closed slice issue: start the slices it was blocking whose blockers are
                     all closed, and when every slice is closed, mark the epic PR ready.
  slices.py sweep    on a schedule, safety net for missed events: for each open epic start
                     ready-but-unstarted slices, retry stuck or failed ones (within the cap) and
                     mark the epic PR ready if every slice is closed. No Claude calls.
  slices.py retry    after a failed slice run: label the slice `agent` again (exit 1 once out of retries).

Env: REPO, ISSUE (the run's origin issue), AGENT_BOT_LOGIN, GH_TOKEN (for gh);
     land also EPIC and PR (the slice PR number, may be empty); chain: ISSUE is the closed slice;
     sweep needs no ISSUE.
Python stdlib only.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import route  # noqa: E402

OUT = Path(".agent-out")
MAX_SLICES = 12
MAX_TITLE = 120
MAX_BODY = 20_000
SLICE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
WAITING = "slice:waiting"
EPIC_LABEL = "type:epic"
MERGE_ATTEMPTS, MERGE_RETRY_SECONDS = 3, 5  # mergeability is computed lazily after PR creation
MAX_RETRIES = 2  # counted with labels `agent:retry-1`, `agent:retry-2` on the slice issue
STUCK_GRACE = timedelta(minutes=10)  # sweep leaves recently touched slices alone
STATE_MARKER = "<!-- agent-state -->"
STATUS = re.compile(r"^\*\*Status:\*\*\s*`?([a-z-]+)", re.M)


class GhError(Exception):
    pass


class GhApi(route.GhApi):
    def request(self, method, path, body=None):
        cmd = ["gh", "api", "-X", method, path]
        if body is not None:
            cmd += ["--input", "-"]
        result = subprocess.run(cmd, input=None if body is None else json.dumps(body),
                                capture_output=True, text=True)
        if result.returncode != 0:
            raise GhError((result.stderr or result.stdout).strip())
        return json.loads(result.stdout) if result.stdout.strip() else None

    def pr_ready(self, repo, number):
        # Draft → ready has no REST endpoint; gh uses GraphQL.
        subprocess.run(["gh", "pr", "ready", str(number), "-R", repo], check=True, capture_output=True, text=True)


def validate(data):
    """Check the agent-written slice list. Returns it normalised, or exits with the first problem."""
    def fail(msg):
        raise SystemExit(f"slices.json: {msg}")

    if not isinstance(data, list) or not 1 <= len(data) <= MAX_SLICES:
        fail(f"must be a list of 1 to {MAX_SLICES} slices")
    seen, out = set(), []
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            fail(f"slice {i} is not an object")
        extra = set(item) - {"id", "title", "body", "depends_on"}
        if extra:
            fail(f"slice {i} has unknown keys: {sorted(extra)}")
        sid, title = item.get("id"), item.get("title")
        body, deps = item.get("body", ""), item.get("depends_on", [])
        if not isinstance(sid, str) or not SLICE_ID.fullmatch(sid) or sid in seen:
            fail(f"slice {i}: id must be a unique short slug (a-z, 0-9, -)")
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE or "\n" in title:
            fail(f"slice {sid}: title must be one line of 1 to {MAX_TITLE} characters")
        if not isinstance(body, str) or len(body) > MAX_BODY:
            fail(f"slice {sid}: body must be a string of at most {MAX_BODY} characters")
        if not isinstance(deps, list) or any(d not in seen for d in deps) or len(set(deps)) != len(deps):
            fail(f"slice {sid}: depends_on must list ids of slices earlier in the list")
        seen.add(sid)
        # A forged marker in the body could not win (ours comes first), but keep bodies clean.
        out.append({"id": sid, "title": title.strip(), "body": body.replace("<!-- agent-slice", "<!-- "),
                    "depends_on": deps})
    return out


def epic_slices(api, repo, epic, owner, bot):
    """Every slice issue of this epic, open or closed, with its parsed marker."""
    issues = api.list(f"repos/{repo}/issues?labels={quote(route.SLICE_LABEL)}&state=all&per_page=100")
    found = []
    for issue in issues:
        if "pull_request" in issue:
            continue
        info = route.slice_info(issue, owner, bot)
        if info and info["epic"] == epic:
            found.append({**issue, "slice": info})
    return found


def start(api, repo, number):
    # Labeling with the App token is what starts the slice run (the caller allows this bot event).
    api.request("POST", f"repos/{repo}/issues/{number}/labels", {"labels": ["agent"]})


def comment(api, repo, number, body):
    api.request("POST", f"repos/{repo}/issues/{number}/comments", {"body": body})


def create(api, repo, epic, owner, bot, path=OUT / "slices.json"):
    if not path.is_file():
        print("no slices.json: nothing to create")
        return []
    try:
        slices = validate(json.loads(path.read_text(encoding="utf-8")))
    except (SystemExit, ValueError) as err:
        comment(api, repo, epic, f"The slice list was rejected, no issues were created: {err}\n\n"
                "Reply `@agent fix the slice list` to correct it.")
        raise SystemExit(f"slices.json rejected: {err}")
    if epic_slices(api, repo, epic, owner, bot):
        raise SystemExit(f"Epic #{epic} already has slice issues. Refusing to create more.")

    numbers, ids, lines = {}, {}, []
    for s in slices:
        deps = [numbers[d] for d in s["depends_on"]]
        body = (
            f"<!-- agent-slice epic={epic} id={s['id']} deps={','.join(map(str, deps))} -->\n"
            f"Slice `{s['id']}` of epic #{epic}. The design is under `docs/design/` on branch "
            f"`agent/issue-{epic}`.\n"
            f"Depends on: {', '.join(f'#{d}' for d in deps) or 'none'}\n\n{s['body']}"
        )
        labels = [route.SLICE_LABEL] + ([WAITING] if deps else [])
        created = api.request("POST", f"repos/{repo}/issues",
                              {"title": f"[#{epic}] {s['title']}", "body": body, "labels": labels})
        numbers[s["id"]] = created["number"]
        ids[s["id"]] = created.get("id")
        lines.append(f"- #{created['number']} `{s['id']}`: {s['title']}"
                     + (f" (after {', '.join(f'#{d}' for d in deps)})" if deps else " (starting now)"))
    link_native(api, repo, epic, slices, numbers, ids)
    for s in slices:
        if not s["depends_on"]:
            start(api, repo, numbers[s["id"]])
    comment(api, repo, epic,
            f"Created {len(slices)} slice issue(s). Each one runs on its own branch and its PR is merged "
            f"into `agent/issue-{epic}` when it finishes, then the issue is closed. Slices start as soon "
            "as their dependencies are closed.\n\n" + "\n".join(lines))
    return list(numbers.values())


def link_native(api, repo, epic, slices, numbers, ids):
    """Best effort: show the slices as GitHub sub-issues and blocked-by links. The marker in each
    body stays the source of truth, so a failing or missing API only costs the display."""
    def post(path, body):
        try:
            api.request("POST", path, body)
        except GhError as err:
            print(f"native link skipped ({path}): {err}")

    for s in slices:
        n = numbers[s["id"]]
        if ids.get(s["id"]) is not None:
            post(f"repos/{repo}/issues/{epic}/sub_issues", {"sub_issue_id": ids[s["id"]]})
        for d in s["depends_on"]:
            if ids.get(d) is not None:
                post(f"repos/{repo}/issues/{n}/dependencies/blocked_by", {"issue_id": ids[d]})


def run_status(path=OUT / "state.md"):
    match = STATUS.search(path.read_text(encoding="utf-8")) if path.is_file() else None
    return match.group(1) if match else None


def retry(api, repo, number):
    """Run a stuck or failed slice again, at most MAX_RETRIES times. True if it was restarted."""
    issue = api.get(f"repos/{repo}/issues/{number}")
    labels = route.label_names(issue)
    if route.SLICE_LABEL not in labels:
        return False
    used = sum(1 for n in range(1, MAX_RETRIES + 1) if f"agent:retry-{n}" in labels)
    if used >= MAX_RETRIES:
        return False
    api.request("POST", f"repos/{repo}/issues/{number}/labels", {"labels": [f"agent:retry-{used + 1}"]})
    comment(api, repo, number, f"The run did not finish. Retrying ({used + 1} of {MAX_RETRIES}).")
    start(api, repo, number)
    return True


def land(api, repo, number, epic, pr, owner, bot, state_path=OUT / "state.md"):
    status = run_status(state_path)
    if status != "ready-for-review":
        print(f"slice #{number} status is {status!r}: not landing")
        if status in ("in-progress", "blocked"):
            retry(api, repo, number)
        return False
    if not pr:
        print(f"slice #{number} has no PR (no commits): not landing")
        return False
    epic_ref = f"agent/issue-{epic}"
    pull = api.get(f"repos/{repo}/pulls/{pr}")
    if pull.get("merged"):
        comment(api, repo, number,
                f"PR #{pr} was already merged into `{epic_ref}`, so this run's commits are not in the epic. "
                f"Ask for follow-up changes on the epic PR instead.")
        return False
    if pull["base"]["ref"] != epic_ref or pull["state"] != "open":
        raise SystemExit(f"PR #{pr} is not an open PR into {epic_ref}. Refusing to merge it.")
    try:
        merge(api, repo, pr, f"Merge slice #{number} into epic #{epic} (#{pr})")
    except GhError as err:
        comment(api, repo, number,
                f"Could not merge PR #{pr} into `{epic_ref}`: {err}\n\n"
                "If it conflicts with slices merged since, reply `@agent merge the epic branch and resolve "
                "the conflicts`.")
        raise SystemExit(1)
    api.request("PATCH", f"repos/{repo}/issues/{number}", {"state": "closed", "state_reason": "completed"})
    comment(api, repo, number, f"Merged into `{epic_ref}` with #{pr}.")
    # Dependents start from the close event (`chain`), with `sweep` as the backstop.
    return True


def merge(api, repo, pr, title):
    for attempt in range(MERGE_ATTEMPTS):
        try:
            return api.request("PUT", f"repos/{repo}/pulls/{pr}/merge", {"merge_method": "merge", "commit_title": title})
        except GhError:
            if attempt == MERGE_ATTEMPTS - 1:
                raise
            time.sleep(MERGE_RETRY_SECONDS)


def completed(issue):
    return issue["state"] == "closed" and issue.get("state_reason") != "not_planned"


def start_ready(api, repo, siblings):
    """Start every waiting slice whose blockers are all closed as completed. Idempotent: skips
    closed slices, slices already labeled `agent`, and slices with an open blocker."""
    done = {s["number"] for s in siblings if completed(s)}
    started = []
    for s in siblings:
        labels = route.label_names(s)
        if s["state"] != "open" or WAITING not in labels or "agent" in labels:
            continue
        if not all(d in done for d in s["slice"]["deps"]):
            continue
        try:
            # Two events at once: only the run whose delete succeeds starts the dependent.
            api.request("DELETE", f"repos/{repo}/issues/{s['number']}/labels/{quote(WAITING)}")
        except GhError:
            continue
        start(api, repo, s["number"])
        started.append(s["number"])
    return started


def chain(api, repo, number, owner, bot):
    """A slice issue was closed: start what it unblocked, or finish the epic. Returns started numbers."""
    issue = api.get(f"repos/{repo}/issues/{number}")
    info = route.slice_info(issue, owner, bot) if route.SLICE_LABEL in route.label_names(issue) else None
    if not info or issue["state"] != "closed":
        print(f"#{number} is not a closed slice of ours: nothing to chain")
        return []
    siblings = epic_slices(api, repo, info["epic"], owner, bot)
    started = start_ready(api, repo, siblings)
    if siblings and all(s["state"] == "closed" for s in siblings):
        finish(api, repo, info["epic"], len(siblings))
    return started


def last_state(api, repo, number):
    comments = api.list(f"repos/{repo}/issues/{number}/comments?per_page=100")
    for c in reversed(comments):
        if (c.get("body") or "").startswith(STATE_MARKER):
            m = STATUS.search(c["body"])
            return m.group(1) if m else None
    return None


def stuck(api, repo, issue, now):
    """Open slice, not waiting, no `agent`, not running, and quiet for STUCK_GRACE: its run ended
    without landing and nothing restarted it. Slices that asked the owner a question are left."""
    labels = set(route.label_names(issue))
    if issue["state"] != "open" or labels & {WAITING, "agent", "agent:working"}:
        return False
    updated = issue.get("updated_at")
    if updated and now - datetime.fromisoformat(updated.replace("Z", "+00:00")) < STUCK_GRACE:
        return False
    return last_state(api, repo, issue["number"]) != "waiting-for-owner"


def sweep(api, repo, owner, bot, now=None):
    now = now or datetime.now(timezone.utc)
    epics = [i for i in api.list(f"repos/{repo}/issues?labels={quote(EPIC_LABEL)}&state=open&per_page=100")
             if "pull_request" not in i]
    result = {"started": [], "retried": []}
    for epic in epics:
        siblings = epic_slices(api, repo, epic["number"], owner, bot)
        if not siblings:
            continue
        result["started"] += start_ready(api, repo, siblings)
        for s in siblings:
            failed = s["state"] == "open" and "agent:failed" in route.label_names(s)
            if failed or stuck(api, repo, s, now):
                if retry(api, repo, s["number"]):
                    result["retried"].append(s["number"])
        if all(s["state"] == "closed" for s in siblings):
            finish(api, repo, epic["number"], len(siblings))
    return result


def finish(api, repo, epic, count):
    """Mark the epic PR ready and tell the owner. Does nothing once the PR is no longer a draft."""
    head = f"{repo.split('/')[0]}:agent/issue-{epic}"
    pulls = api.list(f"repos/{repo}/pulls?head={quote(head)}&state=open")
    if not pulls or not pulls[0].get("draft"):
        return False
    api.pr_ready(repo, pulls[0]["number"])
    comment(api, repo, epic,
            f"All {count} slices are merged into `agent/issue-{epic}`. Review the epic PR "
            f"#{pulls[0]['number']}: it holds the whole feature. Each slice PR is linked from its slice "
            "issue, for tracing back. Comment `@agent ...` on the epic PR for changes.")
    return True


def main():
    env = os.environ
    repo, bot = env["REPO"], env["AGENT_BOT_LOGIN"]
    owner = repo.split("/")[0]
    api = GhApi()
    if sys.argv[1:] == ["create"]:
        create(api, repo, int(env["ISSUE"]), owner, bot)
    elif sys.argv[1:] == ["land"]:
        land(api, repo, int(env["ISSUE"]), int(env["EPIC"]), env.get("PR", ""), owner, bot)
    elif sys.argv[1:] == ["chain"]:
        chain(api, repo, int(env["ISSUE"]), owner, bot)
    elif sys.argv[1:] == ["sweep"]:
        print(sweep(api, repo, owner, bot))
    elif sys.argv[1:] == ["retry"]:
        return 0 if retry(api, repo, int(env["ISSUE"])) else 1
    else:
        raise SystemExit("usage: slices.py create|land|chain|sweep|retry")


if __name__ == "__main__":
    sys.exit(main())
