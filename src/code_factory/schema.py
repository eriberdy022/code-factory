"""Typed data the code factory passes between its states."""

import avalanche as ava
from pydantic import BaseModel, Field


class Ticket(ava.BaseInput):
    """One GitHub issue to ship. `repo` and `issue` are the run's permanent key."""

    repo: str = Field(
        description='GitHub repository as "owner/name".',
        pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$",
    )
    issue: int = Field(description="Issue number in that repository.")
    max_review_rounds: int = Field(
        default=3,
        ge=1,
        description=(
            "Times the AI review may send the PR back before the run stops "
            "and leaves it to a person. A person's own change requests do not count."
        ),
    )


class Issue(BaseModel):
    number: int
    title: str
    body: str
    url: str


class Intake(BaseModel):
    """The issue as read from GitHub, with the branch its fix will merge into."""

    issue: Issue
    base_branch: str
    base_sha: str = Field(description="The base branch's head when the issue was read.")


class Plan(BaseModel):
    summary: str = Field(
        description="What will change and why, in two or three sentences."
    )
    steps: list[str] = Field(
        description="Ordered edits, each naming the file it touches."
    )
    checks: list[str] = Field(
        description="Commands or observations that prove the issue is resolved."
    )


class Change(BaseModel):
    summary: str = Field(
        description="What was changed, for the pull request description."
    )
    commit_message: str = Field(description="One-line imperative commit subject.")
    checks_run: list[str] = Field(description="Each check that was run and its result.")


class PullRequest(BaseModel):
    number: int
    url: str
    head_sha: str = Field(description="The commit the factory last pushed.")


class Review(BaseModel):
    approved: bool = Field(description="True only when the change can merge as it is.")
    summary: str = Field(description="The verdict and its main reason.")
    requested_changes: list[str] = Field(
        description="Each change required before merging; empty when approved."
    )


class WorkOrder(BaseModel):
    """Everything known about a ticket; each state adds its result and passes it on."""

    issue: Issue
    plan: Plan
    base_branch: str
    base_sha: str = Field(description="The base branch's commit the work started from.")
    branch: str
    pull_request: PullRequest | None = None
    reviews: list[Review] = []
    requested_changes: list[str] = Field(
        default=[],
        description="What the next build must fix: from the AI review or a person.",
    )
    sent_back: int = Field(
        default=0, description="Times the AI review sent the PR back to build."
    )


class ReviewRequest(BaseModel):
    """A work order with the pull request's diff against its base branch."""

    order: WorkOrder
    diff: str


class Merged(BaseModel):
    """The run's result: the pull request a person merged."""

    pull_request: str
    merge_commit: str
    merged_by: str
    review_rounds: int
