"""Drive the machine in memory: agents are stubbed, GitHub is faked, git is real.

Every plain step runs for real. The `github` connector is replaced by a fake that
keeps a tiny repository, branches and one pull request in memory. Local git runs
for real in the run's workspace; the build agent's edit is simulated by writing a
file just before the factory stages the working tree. The test driver's fake
clock moves the timers: `advance_time` fires due ticks under the same rules as
the operator.
"""

import os
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import avalanche as ava
import pytest
from avalanche.integrations import ApiKeyCredential, StaticAccounts, use_accounts

from code_factory import flow
from code_factory.flow import code_factory, draft_plan, implement_change, review_change
from code_factory.github import (
    IssueText,
    PersonReview,
    PullRequestState,
    ReviewComment,
    TreeEntry,
)
from code_factory.schema import Change, Intake, Issue, Merged, Plan, Review, WorkOrder
from code_factory.util import run

TICKET = {"repo": "acme/api", "issue": 42}
PLAN = Plan(summary="Fix the bug.", steps=["Edit app.py"], checks=["pytest"])
CHANGE = Change(
    summary="Fixed it.", commit_message="Fix the bug", checks_run=["pytest: ok"]
)
SEND_BACK = Review(
    approved=False, summary="Untested.", requested_changes=["Add a test"]
)
APPROVE = Review(approved=True, summary="Good.", requested_changes=[])

TICK = timedelta(minutes=5)


class FakeGitHub:
    """The connector's tools, answered from a repository kept in memory."""

    def __init__(self) -> None:
        self.blobs = {"b-app": b"print(1)\n", "b-run": b"#!/bin/sh\n"}
        self.trees = {
            "t0": [
                TreeEntry(path="app.py", mode="100644", sha="b-app"),
                TreeEntry(path="bin/run", mode="100755", sha="b-run"),
            ]
        }
        self.commits = {"c0": {"tree": "t0", "parent": None, "message": "init"}}
        self.branches = {"main": "c0"}
        self.pull: PullRequestState | None = None
        self.reviews: list[PersonReview] = []
        self.review_comments: dict[int, list[ReviewComment]] = {}
        self.comments: list[str] = []
        self.labels: set[str] = set()

    def get_issue(self, repo, number):
        return IssueText(
            number=number, title="Bug", body="It breaks.", url="https://x/42"
        )

    def get_default_branch(self, repo):
        return "main"

    def get_branch(self, repo, branch):
        return self.branches.get(branch)

    def get_commit_tree(self, repo, commit):
        return self.commits[commit]["tree"]

    def list_files(self, repo, tree):
        return self.trees[tree]

    def get_blob(self, repo, sha):
        return self.blobs[sha]

    def create_blob(self, repo, content):
        sha = f"b{len(self.blobs)}"
        self.blobs[sha] = content
        return sha

    def create_tree(self, repo, base_tree, entries):
        files = {entry.path: entry for entry in self.trees[base_tree]}
        for entry in entries:
            if entry.sha is None:
                files.pop(entry.path)
            else:
                files[entry.path] = entry
        sha = f"t{len(self.trees)}"
        self.trees[sha] = list(files.values())
        return sha

    def create_commit(self, repo, message, tree, parent):
        sha = f"c{len(self.commits)}"
        self.commits[sha] = {"tree": tree, "parent": parent, "message": message}
        return sha

    def create_branch(self, repo, branch, commit):
        assert branch not in self.branches
        self.branches[branch] = commit

    def move_branch(self, repo, branch, commit):
        assert self.commits[commit]["parent"] == self.branches[branch], (
            "not a fast-forward"
        )
        self.branches[branch] = commit

    def find_pull_request(self, repo, branch):
        return self.get_pull_request(repo, 7) if self.pull else None

    def create_pull_request(self, repo, base, branch, title, body):
        self.pull = PullRequestState(
            number=7, url="https://x/pull/7", state="open", merged=False,
            head_sha="", merge_commit_sha=None, merged_by=None,
        )  # fmt: skip
        return self.get_pull_request(repo, 7)

    def get_pull_request(self, repo, number):
        assert self.pull is not None
        head = self.branches["factory/issue-42"]
        return self.pull.model_copy(update={"head_sha": head})

    def merge(self) -> None:
        assert self.pull is not None
        self.pull = self.pull.model_copy(
            update={
                "state": "closed",
                "merged": True,
                "merge_commit_sha": "m1",
                "merged_by": "ada",
            }
        )

    def list_reviews(self, repo, number):
        return self.reviews

    def list_review_comments(self, repo, number, review):
        return self.review_comments.get(review, [])

    def comment(self, repo, number, body):
        self.comments.append(body)

    def create_label(self, repo, name, color, description):
        pass

    def add_label(self, repo, number, name):
        self.labels.add(name)

    def remove_label(self, repo, number, name):
        self.labels.discard(name)

    def pushed(self) -> list[str]:
        """The factory's commits on the work branch, oldest first."""
        commits, sha = [], self.branches.get("factory/issue-42")
        while sha and sha != "c0":
            commits.append(sha)
            sha = self.commits[sha]["parent"]
        return commits[::-1]

    def files_at(self, commit: str) -> dict[str, bytes]:
        tree = self.trees[self.commits[commit]["tree"]]
        return {entry.path: self.blobs[entry.sha] for entry in tree}


class Agent:
    """Stands in for the build agent's edits: one new line in app.py per build."""

    def __init__(self) -> None:
        self.edits = True
        self.builds = 0
        self.workspace: Path | None = None

    def __call__(self, *command: str, cwd: Path | None = None) -> str:
        if command == ("git", "add", "--all") and self.edits:
            assert cwd is not None
            self.workspace = cwd
            self.builds += 1
            with (cwd / "app.py").open("a") as app:
                app.write(f"print({self.builds + 1})\n")
        return run(*command, cwd=cwd)


def failed_with(message: str) -> pytest.RaisesGroup:
    """The test driver raises a failed step's error inside an exception group."""
    error = pytest.RaisesExc(ava.NonRetryableError, match=message)
    return pytest.RaisesGroup(error, flatten_subgroups=True)


def visits(factory) -> list[tuple[str, str | None]]:
    return [(visit.state, visit.event) for visit in factory.history]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    monkeypatch.setattr(flow, "github", fake)
    accounts = StaticAccounts({"github": ApiKeyCredential(key="unused")})
    with use_accounts(accounts):
        yield fake


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Agent:
    fake = Agent()
    monkeypatch.setattr(flow, "run", fake)
    return fake


def test_a_sent_back_pull_request_is_rebuilt_then_waits_for_a_person_to_merge(
    github: FakeGitHub, agent: Agent
) -> None:
    factory = code_factory.test(
        TICKET,
        stub={
            draft_plan: [PLAN],
            implement_change: [CHANGE, CHANGE],
            review_change: [SEND_BACK, APPROVE],
        },
    )
    assert factory.state == "ready_to_merge"
    assert github.labels == {flow.READY_LABEL}

    # The download kept file modes, and each build became one commit on GitHub.
    assert agent.workspace is not None
    assert os.access(agent.workspace / "bin/run", os.X_OK)
    first, second = github.pushed()
    assert github.commits[second]["parent"] == first
    assert github.files_at(second) == {
        "app.py": b"print(1)\nprint(2)\nprint(3)\n",
        "bin/run": b"#!/bin/sh\n",
    }

    factory.advance_time(TICK)  # nobody has merged yet: stay
    factory.advance_time(TICK)
    github.merge()
    factory.advance_time(TICK)

    assert visits(factory) == [
        ("plan", "planned"),
        ("build", "pr_opened"),
        ("review", "changes_requested"),
        ("build", "pr_opened"),
        ("review", "approved"),
        ("ready_to_merge", "merged"),
        ("merged", None),
    ]
    # Three checks ran inside ready_to_merge; the state was entered once.
    assert [run.result for run in factory.reactions][:2] == [
        "waiting for a person to merge",
        "waiting for a person to merge",
    ]
    assert len(factory.reactions) == 3
    # The exit hook ran once, on the way out of ready_to_merge.
    assert [(run.state, run.target) for run in factory.exits] == [
        ("ready_to_merge", "merged")
    ]
    assert github.labels == set()
    assert factory.handle.result() == Merged(
        pull_request="https://x/pull/7",
        merge_commit="m1",
        merged_by="ada",
        review_rounds=2,
    )
    assert len(github.comments) == 2


def test_a_person_can_send_an_approved_pull_request_back_or_close_it(
    github: FakeGitHub, agent: Agent
) -> None:
    factory = code_factory.test(
        {**TICKET, "max_review_rounds": 1},
        stub={
            draft_plan: [PLAN],
            implement_change: [CHANGE, CHANGE, CHANGE],
            review_change: [SEND_BACK, APPROVE, APPROVE],
        },
    )
    assert factory.state == "ready_to_merge"

    head = github.branches["factory/issue-42"]
    github.reviews = [
        PersonReview(id=3, author="ada", state="CHANGES_REQUESTED", body="Rename it.", commit_id=head)
    ]  # fmt: skip
    factory.send("pr_updated")
    # Rebuilt and reviewed again, though the AI review's limit was used up.
    assert factory.state == "ready_to_merge"
    assert [run.target for run in factory.exits] == ["build"]
    assert len(github.pushed()) == 3

    github.reviews = []
    assert github.pull is not None
    github.pull = github.pull.model_copy(update={"state": "closed"})
    factory.send("pr_updated")

    assert visits(factory)[-3:] == [
        ("review", "approved"),
        ("ready_to_merge", "closed"),
        ("closed", None),
    ]
    assert [run.target for run in factory.exits] == ["build", "closed"]
    assert github.labels == set()
    assert factory.handle.result() is None


def test_only_a_persons_latest_verdict_on_the_pushed_commit_counts(
    github: FakeGitHub, agent: Agent
) -> None:
    factory = code_factory.test(
        TICKET,
        stub={
            draft_plan: [PLAN],
            implement_change: [CHANGE, CHANGE],
            review_change: [APPROVE, APPROVE],
        },
    )
    head = github.branches["factory/issue-42"]
    github.reviews = [
        PersonReview(id=1, author="bob", state="CHANGES_REQUESTED", body="Old.", commit_id="c0"),
        PersonReview(id=2, author="cy", state="CHANGES_REQUESTED", body="No.", commit_id=head),
        PersonReview(id=3, author="ada", state="COMMENTED", body="Hmm.", commit_id=head),
        PersonReview(id=4, author="cy", state="APPROVED", body="", commit_id=head),
        PersonReview(id=5, author="ada", state="CHANGES_REQUESTED", body="Rename it.", commit_id=head),
    ]  # fmt: skip
    github.review_comments = {
        5: [ReviewComment(path="app.py", line=2, body="Use a constant.")]
    }
    factory.send("pr_updated")

    # Only ada's latest verdict on the pushed commit counts, with its inline comments.
    check = factory.reactions[-1]
    assert check.returned_event == "changes_requested"
    assert check.result.requested_changes == [
        "ada: Rename it.",
        "ada on app.py:2: Use a constant.",
    ]
    assert check.result.sent_back == 0  # a person's request is not counted


def test_the_run_stops_for_a_person_when_review_keeps_sending_it_back(
    github: FakeGitHub, agent: Agent
) -> None:
    with failed_with("a person has to take it from here"):
        code_factory.test(
            {**TICKET, "max_review_rounds": 1},
            stub={
                draft_plan: [PLAN],
                implement_change: [CHANGE, CHANGE],
                review_change: [SEND_BACK, SEND_BACK],
            },
        )

    assert len(github.comments) == 2


def test_a_build_that_changes_nothing_fails_instead_of_opening_a_pull_request(
    github: FakeGitHub, agent: Agent
) -> None:
    agent.edits = False

    with failed_with("nothing new to review"):
        code_factory.test(TICKET, stub={draft_plan: [PLAN], implement_change: [CHANGE]})

    assert github.pull is None
    assert github.pushed() == []


def test_the_factory_will_not_push_over_someone_elses_commit(
    github: FakeGitHub, agent: Agent
) -> None:
    factory = code_factory.test(
        TICKET,
        stub={
            draft_plan: [PLAN],
            implement_change: [CHANGE, CHANGE],
            review_change: [APPROVE],
        },
    )
    head = github.branches["factory/issue-42"]
    github.commits["c-them"] = {"tree": "t0", "parent": head, "message": "theirs"}
    github.branches["factory/issue-42"] = "c-them"
    github.reviews = [
        PersonReview(id=3, author="ada", state="CHANGES_REQUESTED", body="Redo.", commit_id=head)
    ]  # fmt: skip

    with failed_with("someone else pushed to it"):
        factory.send("pr_updated")
    assert github.branches["factory/issue-42"] == "c-them"


def test_a_build_entered_again_pushes_on_top_of_its_own_earlier_push(
    github: FakeGitHub, agent: Agent, tmp_path: Path
) -> None:
    # Entry 1 of build pushes, then fails before the pull request is recorded:
    # the work order entry 2 gets still has no pull request.
    repository = SimpleNamespace(path=tmp_path)
    ticket = flow.Ticket(**TICKET)
    issue = Issue(number=42, title="Bug", body="It breaks.", url="https://x/42")
    intake = Intake(issue=issue, base_branch="main", base_sha="c0")
    order = WorkOrder(
        issue=issue, plan=PLAN, base_branch="main", base_sha="c0", branch="factory/issue-42"
    )  # fmt: skip
    flow.download_repository.fn(intake, ticket, repository)

    first = []
    for _entry in range(2):
        flow.start_round.fn(order, ticket, repository)
        first.append(flow.push_change.fn(order, CHANGE, ticket, repository))

    assert github.pushed() == first
    assert github.files_at(first[1])["app.py"] == b"print(1)\nprint(2)\nprint(3)\n"
