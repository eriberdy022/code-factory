"""Code factory: a state machine that takes a GitHub issue to a merged pull request.

The working states (plan, build, review) run a small workflow when they are
entered: an agent does the judgment in the middle, plain steps on either side
talk to GitHub and name the event that moves the machine on. Once the review
approves, ready_to_merge polls GitHub on a timer, or when a webhook says
something changed, without leaving the state. The factory never merges: a person
does, and the machine notices.

GitHub is reached only through the `github` connector, whose token the operator
stores. The repository's files are downloaded into the run's workspace, where a
local git repository, with no remote, tracks what the build agent changed; a
push sends those changes back through the API as one commit.
"""

import os
from datetime import timedelta
from pathlib import Path

import avalanche as ava

from .github import TreeEntry, github
from .schema import (
    Change,
    Intake,
    Issue,
    Merged,
    Plan,
    PullRequest,
    Review,
    ReviewRequest,
    Ticket,
    WorkOrder,
)
from .signature import DraftPlan, ImplementChange, ReviewChange
from .util import run

READ_ONLY = ("Read", "Glob", "Grep")
MAX_DIFF_CHARS = 100_000
READY_LABEL = "factory: ready to merge"
BASE_TAG = "factory-base"  # the downloaded base commit, in the local repository
PUSHED_TAG = "factory-pushed"  # the local commit last pushed to GitHub
PUSHED_FILE = "factory-pushed"  # in .git: the GitHub commit of that last push
LOCAL_GIT = (
    "git",
    "-c",
    "user.name=Code factory",
    "-c",
    "user.email=factory@localhost",
)


# plan


@ava.step(retries=2, integrations=[github])
def read_ticket(ticket: Ticket) -> Intake:
    """Read the issue from GitHub, and the base branch its fix will merge into."""
    issue = github.get_issue(ticket.repo, ticket.issue)
    base_branch = github.get_default_branch(ticket.repo)
    base_sha = github.get_branch(ticket.repo, base_branch)
    if base_sha is None:
        raise ava.NonRetryableError(f"{ticket.repo} has no commit on {base_branch}")
    return Intake(
        issue=Issue(**issue.model_dump()), base_branch=base_branch, base_sha=base_sha
    )


@ava.step(retries=2, integrations=[github])
def download_repository(
    intake: Intake, ticket: Ticket, repository: ava.Workspace
) -> str:
    """Download the base branch's files and record them as the local repository's base."""
    folder = repository.path
    try:
        run(
            "git",
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/tags/{BASE_TAG}",
            cwd=folder,
        )
        return f"{ticket.repo} is already downloaded"  # a retry, or the state entered again
    except RuntimeError:
        pass

    tree = github.get_commit_tree(ticket.repo, intake.base_sha)
    files = [
        entry for entry in github.list_files(ticket.repo, tree) if entry.type == "blob"
    ]
    contents: dict[str, bytes] = {}  # one download per distinct blob
    for entry in files:
        assert entry.sha is not None
        target = (folder / entry.path).resolve()
        if not target.is_relative_to(folder.resolve()):
            raise ava.NonRetryableError(f"{entry.path} points outside the repository")
        if entry.sha not in contents:
            contents[entry.sha] = github.get_blob(ticket.repo, entry.sha)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        if entry.mode == "120000":
            os.symlink(contents[entry.sha].decode(), target)
        else:
            target.write_bytes(contents[entry.sha])
            target.chmod(0o755 if entry.mode == "100755" else 0o644)

    # git add takes the exact list: a tracked file that .gitignore matches is still added.
    run("git", "init", "--quiet", cwd=folder)
    listing = folder / ".git" / "factory-files"
    listing.write_text("\0".join(entry.path for entry in files))
    run(
        "git", "add", "--force", f"--pathspec-from-file={listing}",
        "--pathspec-file-nul", cwd=folder,
    )  # fmt: skip
    message = f"{intake.base_branch} at {intake.base_sha}"
    run(
        *LOCAL_GIT,
        "commit",
        "--quiet",
        "--allow-empty",
        "--message",
        message,
        cwd=folder,
    )
    run("git", "tag", BASE_TAG, cwd=folder)
    return f"downloaded {len(files)} files of {ticket.repo}@{intake.base_sha[:7]}"


@ava.agent_step(
    DraftPlan,
    runtime=ava.runtimes.ClaudeAgent(
        model="claude-sonnet-5-5", builtin_tools=READ_ONLY, max_turns=60
    ),
)
async def draft_plan(
    intake: Intake, repository: ava.Workspace, *, agent: ava.Agent
) -> Plan:
    """Plan the code change that resolves the issue in this repository."""
    return (await agent(issue=intake.issue, repository=repository)).outputs.plan


@ava.step(emits=("planned",))
def open_work_order(intake: Intake, plan: Plan) -> ava.Event[WorkOrder]:
    """Record the plan in a work order and send it to the build state."""
    order = WorkOrder(
        issue=intake.issue,
        plan=plan,
        base_branch=intake.base_branch,
        base_sha=intake.base_sha,
        branch=f"factory/issue-{intake.issue.number}",
    )
    return ava.event("planned", order)


# build


@ava.step
def start_round(
    order: WorkOrder, ticket: Ticket, repository: ava.Workspace
) -> WorkOrder:
    """Check out the work order's local branch, creating it on the first round.

    Stops the run once the AI review has sent the pull request back more
    often than the ticket allows; a person's change requests are not counted.
    """
    if order.sent_back > ticket.max_review_rounds:
        assert order.pull_request is not None
        raise ava.NonRetryableError(
            f"{order.pull_request.url} was sent back {order.sent_back} times by the "
            "AI review; a person has to take it from here"
        )
    folder = repository.path
    if run("git", "branch", "--list", order.branch, cwd=folder):
        run("git", "checkout", "--quiet", order.branch, cwd=folder)
    else:
        run("git", "checkout", "--quiet", "-b", order.branch, BASE_TAG, cwd=folder)
    return order


@ava.agent_step(
    ImplementChange,
    runtime=ava.runtimes.ClaudeAgent(
        model="claude-opus-5-5",
        builtin_tools=(*READ_ONLY, "Edit", "Write", "Bash"),
        max_turns=150,
    ),
)
async def implement_change(
    order: WorkOrder, repository: ava.Workspace, *, agent: ava.Agent
) -> Change:
    """Edit the repository to implement the plan, or the changes it was sent back for."""
    result = await agent(
        issue=order.issue,
        plan=order.plan,
        requested_changes=order.requested_changes,
        repository=repository,
    )
    return result.outputs.change


@ava.step(retries=2, integrations=[github])
def push_change(
    order: WorkOrder, change: Change, ticket: Ticket, repository: ava.Workspace
) -> str:
    """Commit the agent's edits and push them to the work branch as one GitHub commit.

    Returns the pushed commit. Refuses when the build changed nothing, or when
    someone else moved the branch on GitHub since the factory last pushed.
    """
    folder = repository.path
    # Written by every push, so an entry of build that ran again after an earlier
    # one pushed and then failed knows that push was the factory's own.
    record = folder / ".git" / PUSHED_FILE
    last_push = record.read_text() if record.exists() else None
    run("git", "add", "--all", cwd=folder)
    if run("git", "status", "--porcelain", cwd=folder):
        run(
            *LOCAL_GIT,
            "commit",
            "--quiet",
            "--message",
            change.commit_message,
            cwd=folder,
        )

    # The local commit that matches GitHub's head of the branch, and that head.
    if last_push is None:
        since, parent = BASE_TAG, order.base_sha
    else:
        since, parent = PUSHED_TAG, last_push
    head_tree, since_tree = (
        run("git", "rev-parse", f"{ref}^{{tree}}", cwd=folder)
        for ref in ("HEAD", since)
    )
    if head_tree == since_tree:
        raise ava.NonRetryableError("the build left nothing new to review")

    # Each changed path: ":old_mode new_mode old_sha new_sha status", then the path.
    raw = run("git", "diff", "--raw", "--no-renames", "-z", since, "HEAD", cwd=folder)
    fields = raw.strip("\0").split("\0")
    entries = []
    for meta, path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode, *_, status = meta.lstrip(":").split()
        if status == "D":
            entries.append(TreeEntry(path=path, mode=old_mode, sha=None))
            continue
        file = Path(folder, path)
        content = (
            os.readlink(file).encode() if new_mode == "120000" else file.read_bytes()
        )
        sha = github.create_blob(ticket.repo, content)
        entries.append(TreeEntry(path=path, mode=new_mode, sha=sha))
    base_tree = github.get_commit_tree(ticket.repo, parent)
    tree = github.create_tree(ticket.repo, base_tree, entries)

    head = github.get_branch(ticket.repo, order.branch)
    if head is not None and github.get_commit_tree(ticket.repo, head) == tree:
        pushed = head  # an earlier attempt of this step already pushed it
    elif head not in (None, parent) or (head is None and last_push):
        raise ava.NonRetryableError(
            f"{order.branch} on GitHub is at {head}, not at the factory's last push "
            f"{parent[:7]}: someone else pushed to it. Move their commits off the "
            "branch, or close the pull request."
        )
    else:
        pushed = github.create_commit(ticket.repo, change.commit_message, tree, parent)
        if head is None:
            github.create_branch(ticket.repo, order.branch, pushed)
        else:
            github.move_branch(ticket.repo, order.branch, pushed)
    run("git", "tag", "--force", PUSHED_TAG, "HEAD", cwd=folder)
    record.write_text(pushed)
    return pushed


@ava.step(retries=2, emits=("pr_opened",), integrations=[github])
def open_pull_request(
    order: WorkOrder, change: Change, pushed: str, ticket: Ticket
) -> ava.Event[WorkOrder]:
    """Open the pull request on the first round, then send it to review."""
    found = github.find_pull_request(ticket.repo, order.branch)
    if found is None:  # later rounds pushed to the pull request already open
        checks = "\n".join(f"- {check}" for check in change.checks_run)
        body = (
            f"Closes #{order.issue.number}\n\n{change.summary}\n\n### Checks\n{checks}"
        )
        found = github.create_pull_request(
            ticket.repo, order.base_branch, order.branch, order.issue.title, body
        )
    pull_request = PullRequest(number=found.number, url=found.url, head_sha=pushed)
    update = {"pull_request": pull_request, "requested_changes": []}
    return ava.event("pr_opened", order.model_copy(update=update))


# review


@ava.step
def read_pull_request(order: WorkOrder, repository: ava.Workspace) -> ReviewRequest:
    """Collect the pull request's diff against the base it started from."""
    diff = run("git", "diff", BASE_TAG, "HEAD", cwd=repository.path)
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n[diff truncated: read the files for the rest]"
    return ReviewRequest(order=order, diff=diff)


@ava.agent_step(
    ReviewChange,
    runtime=ava.runtimes.ClaudeAgent(
        model="claude-sonnet-5-5", builtin_tools=READ_ONLY, max_turns=60
    ),
)
async def review_change(
    request: ReviewRequest, repository: ava.Workspace, *, agent: ava.Agent
) -> Review:
    """Review the pull request's diff and decide whether it can merge."""
    result = await agent(
        issue=request.order.issue,
        plan=request.order.plan,
        diff=request.diff,
        repository=repository,
    )
    return result.outputs.review


@ava.step(retries=2, emits=("approved", "changes_requested"), integrations=[github])
def submit_review(
    request: ReviewRequest, review: Review, ticket: Ticket
) -> ava.Event[WorkOrder]:
    """Post the review on the pull request, then mark it ready or send it back to build."""
    order = request.order
    assert order.pull_request is not None
    approved = review.approved and not review.requested_changes

    verdict = "approved" if approved else "changes requested"
    changes = "\n".join(f"- {change}" for change in review.requested_changes)
    comment = f"**Code factory review: {verdict}**\n\n{review.summary}\n\n{changes}"
    github.comment(ticket.repo, order.pull_request.number, comment.strip())

    order = order.model_copy(update={"reviews": [*order.reviews, review]})
    if approved:
        return ava.event("approved", order)
    update = {
        "requested_changes": review.requested_changes,
        "sent_back": order.sent_back + 1,
    }
    return ava.event("changes_requested", order.model_copy(update=update))


# ready to merge


@ava.step(integrations=[github])
def label_ready(order: WorkOrder, ticket: Ticket) -> str:
    """Label the approved pull request so people can find what is theirs to merge."""
    assert order.pull_request is not None
    github.create_label(
        ticket.repo, READY_LABEL, "0e8a16", "Approved by the code factory"
    )
    github.add_label(ticket.repo, order.pull_request.number, READY_LABEL)
    return f"{order.pull_request.url} is ready for a person to merge"


@ava.step(emits=("merged", "closed", "changes_requested"), integrations=[github])
def check_pull_request(order: WorkOrder, ticket: Ticket) -> ava.Event[WorkOrder] | str:
    """See whether a person merged the pull request, closed it, or asked for changes.

    Runs every 5 minutes while the pull request is ready to merge, and whenever a
    webhook sends `pr_updated`. Only a reviewer's latest verdict counts, and only
    when it was given on the commit the factory last pushed.
    """
    assert order.pull_request is not None
    number = order.pull_request.number
    pull = github.get_pull_request(ticket.repo, number)
    if pull.merged:
        return ava.event("merged", order)
    if pull.state == "closed":
        return ava.event("closed", order)

    latest = {}  # each reviewer's last verdict; comments are not verdicts
    for review in github.list_reviews(ticket.repo, number):
        if review.state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[review.author] = review
    requests = []
    for review in latest.values():
        if review.state != "CHANGES_REQUESTED":
            continue
        if review.commit_id != order.pull_request.head_sha:
            continue
        if review.body:
            requests.append(f"{review.author}: {review.body}")
        for comment in github.list_review_comments(ticket.repo, number, review.id):
            where = f"{comment.path}:{comment.line}" if comment.line else comment.path
            requests.append(f"{review.author} on {where}: {comment.body}")
    if requests:
        update = {"requested_changes": requests}
        return ava.event("changes_requested", order.model_copy(update=update))
    return "waiting for a person to merge"


@ava.step(integrations=[github])
def unlabel_ready(order: WorkOrder, ticket: Ticket) -> str:
    """Take the ready label off, whichever way the pull request left ready_to_merge."""
    assert order.pull_request is not None
    github.remove_label(ticket.repo, order.pull_request.number, READY_LABEL)
    return f"removed '{READY_LABEL}' from {order.pull_request.url}"


@ava.step(integrations=[github])
def report_merged(order: WorkOrder, ticket: Ticket) -> Merged:
    """Report who merged the pull request and as which commit."""
    assert order.pull_request is not None
    pull = github.get_pull_request(ticket.repo, order.pull_request.number)
    assert pull.merge_commit_sha is not None
    return Merged(
        pull_request=pull.url,
        merge_commit=pull.merge_commit_sha,
        merged_by=pull.merged_by or "unknown",
        review_rounds=len(order.reviews),
    )


# states


@ava.workflow(input=Ticket, emits=("planned",))
def plan_work():
    """Read the issue, download the repository, have an agent plan the change."""
    return (
        (intake := read_ticket())
        >> download_repository(intake, repository=ava.Workspace())
        >> (plan := draft_plan(intake, repository=ava.Workspace()))
        >> open_work_order(intake, plan)
    )


@ava.workflow(input=Ticket, emits=("pr_opened",))
def write_code():
    """Have an agent write the change on the work branch, push it, open its pull request."""
    return (
        (order := start_round(repository=ava.Workspace()))
        >> (change := implement_change(order, repository=ava.Workspace()))
        >> (pushed := push_change(order, change, repository=ava.Workspace()))
        >> open_pull_request(order, change, pushed)
    )


@ava.workflow(input=Ticket, emits=("approved", "changes_requested"))
def ai_review():
    """Have an agent review the pull request's diff and post its verdict."""
    return (
        (request := read_pull_request(repository=ava.Workspace()))
        >> (review := review_change(request, repository=ava.Workspace()))
        >> submit_review(request, review)
    )


@ava.machine(input=Ticket, key=("repo", "issue"))
def code_factory():
    """Take one GitHub issue to a pull request a person merges, looping on review."""
    plan = ava.state(plan_work, initial=True)
    build = ava.state(write_code)
    review = ava.state(ai_review)
    ready_to_merge = ava.state(on_entry=label_ready, on_exit=unlabel_ready)
    merged = ava.state(on_entry=report_merged, final=True)
    closed = ava.state(final=True)

    plan.on("planned") >> build
    build.on("pr_opened") >> review
    review.on("changes_requested") >> build
    review.on("approved") >> ready_to_merge

    ready_to_merge.every(timedelta(minutes=5), run=check_pull_request)
    ready_to_merge.on("pr_updated", run=check_pull_request)
    ready_to_merge.on("merged") >> merged
    ready_to_merge.on("closed") >> closed
    ready_to_merge.on("changes_requested") >> build
