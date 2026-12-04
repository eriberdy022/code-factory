"""The GitHub REST API, as the factory's one integration.

The token is stored by the operator (`ava connect github`), never by the code. Its
client reaches api.github.com only, so the code itself moves through the Git Data
API too: files are read as blobs of a tree, and a push is new blobs, a tree, a
commit and a moved branch.
"""

import base64
from typing import Any
from urllib.parse import quote

import avalanche as ava
import httpx
from pydantic import BaseModel

HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


class IssueText(BaseModel):
    number: int
    title: str
    body: str
    url: str


class TreeEntry(BaseModel):
    """One file of a tree. `sha` None deletes the path when creating a tree."""

    path: str
    mode: str
    type: str = "blob"
    sha: str | None


class PullRequestState(BaseModel):
    number: int
    url: str
    state: str  # "open" or "closed"
    merged: bool
    head_sha: str
    merge_commit_sha: str | None
    merged_by: str | None


class PersonReview(BaseModel):
    id: int
    author: str
    state: str  # APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED
    body: str
    commit_id: str


class ReviewComment(BaseModel):
    path: str
    line: int | None
    body: str


class GitHub(ava.Connector):
    """GitHub, with a fine-grained token that can write the repositories it works on."""

    name = "github"
    display_name = "GitHub"
    base_url = "https://api.github.com"
    auth = ava.ApiKey(header="Authorization", prefix="Bearer ")

    def _call(
        self, method: str, path: str, *, ok: tuple[int, ...] = (), **kwargs: Any
    ) -> httpx.Response:
        response = self.client.request(method, path, headers=HEADERS, **kwargs)
        if response.status_code in ok:
            return response
        if response.status_code in (401, 403, 404, 422):
            raise ava.NonRetryableError(
                f"GitHub {method} {path} answered {response.status_code}: {response.text[:500]}"
            )
        response.raise_for_status()  # 5xx and rate limits: the step's retries apply
        return response

    # repository

    @ava.tool
    def get_issue(self, repo: str, number: int) -> IssueText:
        """Read one issue of a repository."""
        issue = self._call("GET", f"/repos/{repo}/issues/{number}").json()
        return IssueText(
            number=issue["number"],
            title=issue["title"],
            body=issue["body"] or "",
            url=issue["html_url"],
        )

    @ava.tool
    def get_default_branch(self, repo: str) -> str:
        """The name of the repository's default branch."""
        return self._call("GET", f"/repos/{repo}").json()["default_branch"]

    @ava.tool
    def get_branch(self, repo: str, branch: str) -> str | None:
        """The commit a branch points at, or None when the branch does not exist."""
        response = self._call("GET", f"/repos/{repo}/git/ref/heads/{branch}", ok=(404,))
        return None if response.status_code == 404 else response.json()["object"]["sha"]

    @ava.tool
    def get_commit_tree(self, repo: str, commit: str) -> str:
        """The tree of a commit."""
        return self._call("GET", f"/repos/{repo}/git/commits/{commit}").json()["tree"][
            "sha"
        ]

    @ava.tool
    def list_files(self, repo: str, tree: str) -> list[TreeEntry]:
        """Every entry of a tree, recursively."""
        found = self._call(
            "GET", f"/repos/{repo}/git/trees/{tree}", params={"recursive": "1"}
        ).json()
        if found["truncated"]:
            raise ava.NonRetryableError(
                f"{repo} has too many files for the GitHub tree API to list at once"
            )
        return [
            TreeEntry(path=e["path"], mode=e["mode"], type=e["type"], sha=e["sha"])
            for e in found["tree"]
        ]

    @ava.tool
    def get_blob(self, repo: str, sha: str) -> bytes:
        """The content of a file."""
        blob = self._call("GET", f"/repos/{repo}/git/blobs/{sha}").json()
        return base64.b64decode(blob["content"])

    # push

    @ava.tool
    def create_blob(self, repo: str, content: bytes) -> str:
        """Store a file's content and return its sha."""
        payload = {"content": base64.b64encode(content).decode(), "encoding": "base64"}
        return self._call("POST", f"/repos/{repo}/git/blobs", json=payload).json()[
            "sha"
        ]

    @ava.tool
    def create_tree(self, repo: str, base_tree: str, entries: list[TreeEntry]) -> str:
        """A tree made of base_tree with these entries written or deleted."""
        payload = {
            "base_tree": base_tree,
            "tree": [entry.model_dump() for entry in entries],
        }
        return self._call("POST", f"/repos/{repo}/git/trees", json=payload).json()[
            "sha"
        ]

    @ava.tool
    def create_commit(self, repo: str, message: str, tree: str, parent: str) -> str:
        """A commit of tree on top of parent."""
        payload = {"message": message, "tree": tree, "parents": [parent]}
        return self._call("POST", f"/repos/{repo}/git/commits", json=payload).json()[
            "sha"
        ]

    @ava.tool
    def create_branch(self, repo: str, branch: str, commit: str) -> None:
        """Create a branch at a commit."""
        payload = {"ref": f"refs/heads/{branch}", "sha": commit}
        self._call("POST", f"/repos/{repo}/git/refs", json=payload)

    @ava.tool
    def move_branch(self, repo: str, branch: str, commit: str) -> None:
        """Move a branch forward to a commit that descends from its head."""
        payload = {"sha": commit, "force": False}
        self._call("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", json=payload)

    # pull requests

    @ava.tool
    def find_pull_request(self, repo: str, branch: str) -> PullRequestState | None:
        """The open pull request from a branch of the same repository, if any."""
        owner = repo.split("/")[0]
        found = self._call(
            "GET",
            f"/repos/{repo}/pulls",
            params={"head": f"{owner}:{branch}", "state": "open"},
        ).json()
        return self.get_pull_request(repo, found[0]["number"]) if found else None

    @ava.tool
    def create_pull_request(
        self, repo: str, base: str, branch: str, title: str, body: str
    ) -> PullRequestState:
        """Open a pull request from branch into base."""
        payload = {"base": base, "head": branch, "title": title, "body": body}
        created = self._call("POST", f"/repos/{repo}/pulls", json=payload).json()
        return self.get_pull_request(repo, created["number"])

    @ava.tool
    def get_pull_request(self, repo: str, number: int) -> PullRequestState:
        """A pull request's state, head and, once merged, its merge commit."""
        pull = self._call("GET", f"/repos/{repo}/pulls/{number}").json()
        return PullRequestState(
            number=pull["number"],
            url=pull["html_url"],
            state=pull["state"],
            merged=pull["merged"],
            head_sha=pull["head"]["sha"],
            merge_commit_sha=pull["merge_commit_sha"] if pull["merged"] else None,
            merged_by=(pull["merged_by"] or {}).get("login"),
        )

    @ava.tool
    def list_reviews(self, repo: str, number: int) -> list[PersonReview]:
        """The reviews of a pull request, oldest first."""
        reviews, page = [], 1
        while True:
            batch = self._call(
                "GET",
                f"/repos/{repo}/pulls/{number}/reviews",
                params={"per_page": 100, "page": page},
            ).json()
            reviews += batch
            if len(batch) < 100:
                break
            page += 1
        return [
            PersonReview(
                id=r["id"],
                author=(r["user"] or {}).get("login", "ghost"),
                state=r["state"],
                body=r["body"] or "",
                commit_id=r["commit_id"] or "",
            )
            for r in reviews
        ]

    @ava.tool
    def list_review_comments(
        self, repo: str, number: int, review: int
    ) -> list[ReviewComment]:
        """The inline comments of one review."""
        comments = self._call(
            "GET",
            f"/repos/{repo}/pulls/{number}/reviews/{review}/comments",
            params={"per_page": 100},
        ).json()
        return [
            ReviewComment(path=c["path"], line=c.get("line"), body=c["body"])
            for c in comments
        ]

    @ava.tool
    def comment(self, repo: str, number: int, body: str) -> None:
        """Add a comment to an issue or pull request."""
        self._call(
            "POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body}
        )

    @ava.tool
    def create_label(self, repo: str, name: str, color: str, description: str) -> None:
        """Create a label, unless the repository already has it."""
        payload = {"name": name, "color": color, "description": description}
        self._call("POST", f"/repos/{repo}/labels", json=payload, ok=(422,))

    @ava.tool
    def add_label(self, repo: str, number: int, name: str) -> None:
        """Put a label on an issue or pull request."""
        payload = {"labels": [name]}
        self._call("POST", f"/repos/{repo}/issues/{number}/labels", json=payload)

    @ava.tool
    def remove_label(self, repo: str, number: int, name: str) -> None:
        """Take a label off an issue or pull request; a missing label is fine."""
        path = f"/repos/{repo}/issues/{number}/labels/{quote(name, safe='')}"
        self._call("DELETE", path, ok=(404,))


github = GitHub()
