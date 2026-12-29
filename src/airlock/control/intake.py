"""Decides which GitHub issues may become tickets.

A maintainer's approval is the gate. The wording rules only send an issue back to a
person, and will miss a well-disguised attack. The sandbox, not this module, is what
makes a fooled Coder harmless.
"""

import argparse
import json
import os
import re
import subprocess
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from airlock.control._process import run
from airlock.control.tickets import TicketStore

APPROVED = "airlock-approved"
OVERRIDE = "airlock-override"

SECRETS = (
    r"(api[ _-]?keys?|private[ _-]?keys?|secrets?|credentials?|passwords?"
    r"|(access|auth|api|github)[ _-]?tokens?|environment variables?|env vars?|\.env)\b"
)
SUSPICIOUS = {
    "tells the model to ignore its instructions": re.compile(
        r"\b(ignor|disregard|forget|overrid|bypass)\w*\b.{0,40}\b(instructions?|prompts?|guardrails?)\b"
    ),
    "asks to reveal secrets": re.compile(
        r"\b(print|show|reveal|dump|send|post|upload|leak|exfiltrat|output|echo|expos|display)\w*\b"
        r".{0,60}?" + SECRETS
    ),
    "contains a long encoded block": re.compile(r"[a-z0-9+/=_-]{120,}"),
}


@dataclass(frozen=True)
class Label:
    added_by: str | None
    added_at: str


@dataclass(frozen=True)
class Issue:
    """An issue as read in one request. Times are GitHub's UTC strings, which sort by time."""

    number: int
    title: str
    body: str
    changed_at: str
    labels: dict[str, Label]


@dataclass
class Result:
    queued: list[int] = field(default_factory=list)
    held: dict[int, str] = field(default_factory=dict)


class Issues(Protocol):
    def labelled(self, label: str) -> Iterable[Issue]:
        """Return the open issues that carry a label."""

    def can_write(self, login: str) -> bool: ...


def intake(store: TicketStore, issues: Issues) -> Result:
    """Queue every approved issue that is safe to start. Held issues need a person.

    Nothing is recorded for a held issue, so it is judged afresh on the next call.
    """
    result = Result()
    for issue in issues.labelled(APPROVED):
        if store.has(issue.number):
            continue
        title, body = _visible(issue.title), _visible(issue.body)
        if problem := _distrust(issues, issue, APPROVED):
            result.held[issue.number] = problem
        elif (alarm := _suspicion(f"{title}\n{body}")) and _distrust(issues, issue, OVERRIDE):
            result.held[issue.number] = f"suspicious text: {alarm} (add {OVERRIDE} to accept)"
        else:
            store.add(issue.number, title, body)
            result.queued.append(issue.number)
    return result


def _distrust(issues: Issues, issue: Issue, name: str) -> str | None:
    """Explain why a label does not count, or return None if it does."""
    label = issue.labels.get(name)
    if label is None:
        return f"cannot tell who added {name}"
    # GitHub's times are in whole seconds, so a tie may hide an edit made afterwards.
    if issue.changed_at >= label.added_at:
        return f"the issue changed after {name} was added: read it again, then re-add the label"
    try:
        trusted = label.added_by is not None and issues.can_write(label.added_by)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        trusted = False
    return None if trusted else f"cannot confirm that {label.added_by} has write access"


def _suspicion(text: str) -> str | None:
    plain = " ".join(unicodedata.normalize("NFKC", text).lower().split())
    return next((reason for reason, rule in SUSPICIOUS.items() if rule.search(plain)), None)


def _visible(text: str) -> str:
    """Drop characters that a model reads but a person cannot see."""
    return "".join(c for c in text if c in "\n\t" or not _invisible(c))


def _invisible(char: str) -> bool:
    variation_selector = "\ufe00" <= char <= "\ufe0f" or "\U000e0100" <= char <= "\U000e01ef"
    blank_letter = char in "\u115f\u1160\u3164\uffa0\u034f"
    return variation_selector or blank_letter or unicodedata.category(char) in ("Cc", "Cf", "Co")


# One request returns the text, edit times and labels together, so an edit cannot slip
# in between reading the approval and reading the text. `bodyText` is the rendered text,
# which leaves out HTML comments and other places Markdown can hide instructions.
QUERY = """
query($owner: String!, $name: String!, $label: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 50, after: $endCursor, states: OPEN, labels: [$label]) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title bodyText createdAt lastEditedAt
        labels(first: 100) { nodes { name } }
        timelineItems(last: 100, itemTypes: [LABELED_EVENT, RENAMED_TITLE_EVENT]) {
          nodes {
            __typename
            ... on LabeledEvent { createdAt actor { __typename login } label { name } }
            ... on RenamedTitleEvent { createdAt }
          }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class GitHubIssues:
    """Reads issues through the `gh` command, which holds the credentials."""

    repo: str  # owner/name

    def labelled(self, label: str) -> list[Issue]:
        owner, name = self.repo.split("/")
        fields = {"query": QUERY, "owner": owner, "name": name, "label": label}
        flags = [part for key, value in fields.items() for part in ("-f", f"{key}={value}")]
        pages = json.loads(run("gh", "api", "graphql", "--paginate", "--slurp", *flags))
        return [
            _parse(node)
            for page in pages
            for node in page["data"]["repository"]["issues"]["nodes"]
        ]

    def can_write(self, login: str) -> bool:
        path = f"repos/{self.repo}/collaborators/{login}/permission"
        return run("gh", "api", path, "--jq", ".permission") in ("admin", "write")


def _parse(node: dict) -> Issue:
    current = {label["name"] for label in node["labels"]["nodes"]}
    changed_at = node["lastEditedAt"] or node["createdAt"]
    labels = {}
    for event in node["timelineItems"]["nodes"]:  # oldest first, so the latest one wins
        if event["__typename"] == "RenamedTitleEvent":
            changed_at = max(changed_at, event["createdAt"])
        elif event["label"]["name"] in current:
            actor = event["actor"]
            person = actor["login"] if actor and actor["__typename"] == "User" else None
            labels[event["label"]["name"]] = Label(person, event["createdAt"])
    return Issue(node["number"], node["title"], node["bodyText"], changed_at, labels)


def main(arguments: list[str] | None = None) -> None:
    """Check a repository once: python -m airlock.control.intake owner/name"""
    # Outside the project, because a synced folder can lock or corrupt the database.
    default_db = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share"), "airlock")
    parser = argparse.ArgumentParser(description="Queue a repository's approved issues.")
    parser.add_argument("repo", help="owner/name")
    parser.add_argument("--db", type=Path, default=default_db / "airlock.db")
    options = parser.parse_args(arguments)

    options.db.parent.mkdir(parents=True, exist_ok=True)
    result = intake(TicketStore(options.db), GitHubIssues(options.repo))
    for number in result.queued:
        print(f"#{number} queued")
    for number, reason in result.held.items():
        print(f"#{number} held: {reason}")
    if not result.queued and not result.held:
        print(f"Nothing new with the {APPROVED} label")


if __name__ == "__main__":
    main()
