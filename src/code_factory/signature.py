"""Instructions for the factory's three agents. Each docstring is one agent's prompt."""

import avalanche as ava

from .schema import Change, Issue, Plan, Review


class DraftPlan(ava.Signature):
    """Plan the code change that resolves the issue in this repository.

    You are working in a fresh copy of the repository. Read the issue, then read
    the code it concerns until you know where the change belongs and how the
    project tests such code. Do not edit any file.

    Write a plan another engineer can follow without rereading the issue: the
    smallest set of edits that resolves it, in order, each naming its file, and
    the checks that prove it works (the project's own test or lint commands where
    they exist). If the issue is ambiguous, choose the narrowest reasonable
    reading and say so in the summary.
    """

    issue: Issue = ava.InputField(desc="The GitHub issue to resolve.")
    repository: ava.Workspace = ava.InputField(desc="A copy of the repository.")
    plan: Plan = ava.OutputField(desc="The implementation plan.")


class ImplementChange(ava.Signature):
    """Edit the repository so that it resolves the issue as planned.

    You are working in a copy of the repository, on the branch for this issue.
    When `requested_changes` is empty, implement the plan. Otherwise the branch
    already holds an earlier attempt that was sent back by the AI reviewer or by
    a person: keep that work and make every requested change.

    Follow the conventions of the surrounding code and add or update tests for
    the behavior you change. Run the plan's checks and fix what fails; report
    each check you ran with its real result, including any you could not run.

    Leave version control alone: do not commit, push, switch branches or open a
    pull request. The factory commits everything left in the working tree.
    """

    issue: Issue = ava.InputField(desc="The GitHub issue to resolve.")
    plan: Plan = ava.InputField(desc="The plan to implement.")
    requested_changes: list[str] = ava.InputField(
        desc="Changes required by the last review; empty on the first attempt."
    )
    repository: ava.Workspace = ava.InputField(desc="A copy of the repository.")
    change: Change = ava.OutputField(desc="What was changed and how it was checked.")


class ReviewChange(ava.Signature):
    """Review the pull request's diff and decide whether it can merge.

    You are working in a copy of the repository with the pull request's branch
    checked out; read any file you need for context. Do not edit anything.

    Approve only when the diff resolves the issue, does what the plan set out to
    do, is correct, and is tested like the code around it. Request changes for
    bugs, missing or broken tests, unrelated edits and anything that would break
    callers. Do not request changes for style preferences the project does not
    enforce. Each requested change must name the file and say exactly what to do,
    so that it can be acted on without asking you.
    """

    issue: Issue = ava.InputField(desc="The GitHub issue the change must resolve.")
    plan: Plan = ava.InputField(desc="The plan the change was built from.")
    diff: str = ava.InputField(desc="The pull request's diff against its base branch.")
    repository: ava.Workspace = ava.InputField(
        desc="A copy of the repository on the pull request's branch."
    )
    review: Review = ava.OutputField(desc="The verdict.")
