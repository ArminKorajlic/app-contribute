#!/usr/bin/env python3
"""Save, show and post one Respond-to-feedback result (the contract is respond-result.md).

An agent answering a PR's review feedback never publishes anything itself. `save`
records the finished work for the owner to read in Contribute; `post` is the only
command with public effects. It publishes only after it has spent the owner's one-time confirmation
of this Post, made on Möbius's own sheet (the gate, below), and then it re-checks the owner's approval and the PR.

The input of `save` is JSON: points, replies, description, rerequest, tests, and optionally screenshots
(`[{"name": "before-desktop.png", "path": "/absolute/file.png", "alt": "one line"}]`, each shown in the
description as `![alt](screenshot:before-desktop.png)`) and choices (2 or 3 ways to fix a point that the owner picks between:
respond_choices.py). A result with choices waits for the owner and cannot be posted; the one saved after they pick may mark a
point their pick decided with `"choice": {"id": "c1", "answer": "keep", "label": "…"}`. The full contract is respond-result.md.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator
from urllib.error import HTTPError
from urllib.parse import quote

from agent_snapshot import find_ledger
from review_prs import find_app_id, load_core
import respond_choices as choices
import respond_lifecycle as lifecycle
import respond_screenshots as shots


EXIT_BAD_INPUT = 2  # nothing was written
EXIT_REFUSED = 3  # a check failed before any public step
EXIT_FAILED = 4  # `post` stopped part-way; its receipts keep what was done

RESULT_VERSION = 1
# THE GATE on `post` (respond-result.md, "The gate"). The agent can write the approval file itself, so a matching approval does not
# show the owner pressed Post. `post` publishes only after it has spent the grant that Möbius records when the owner taps Post on its
# own sheet (spend_owner_grant); the app asks for that grant (respond-flow.js, approveResponse) for exactly this result and chat.
GH_TIMEOUT = 60
GIT_TIMEOUT = 300
# How long `post` lets GitHub's PR record catch up with a push it just made (await_pull_head).
PULL_HEAD_SETTLE_SECONDS = 30
PULL_HEAD_POLL_SECONDS = 2

# The caps of respond-result.md ("The result"), counted in characters.
MAX_POINTS = 30
MAX_TITLE = 160
MAX_ANSWER = 400
MAX_REVIEWER = 60
MAX_REPLIES = 12
MAX_REPLY = 20_000
MAX_DESCRIPTION = 60_000
MAX_LOGINS = 10
MAX_TESTS = 500
MAX_COMMITS = 60
MAX_COMMIT_TITLE = 300
MAX_FILES = 300
MAX_LOOKUP_PAGES = 10  # of 100 comments: where a reply that may have gone out is looked for
MAX_PATH = 4096  # Linux PATH_MAX: no checkout holds a longer one, so the app can read every path Git reports
MAX_FILE_PATCH = 60_000
MAX_ALL_PATCHES = 400_000
# The app reads these numbers in JavaScript, where larger integers lose precision.
MAX_SAFE_INTEGER = 2**53 - 1

INPUT_KEYS = ("points", "replies", "description", "rerequest", "tests")
OPTIONAL_INPUT_KEYS = ("screenshots", "choices")  # absent means none, so an older brief still saves
POINT_KEYS = ("reviewer", "title", "ending", "commit", "answer")
OPTIONAL_POINT_KEYS = ("choice",)  # outside the digest: it is the card's note, never posted
REPLY_KEYS = ("body", "reply_to")
ENDINGS = ("fixed", "not_valid", "out_of_scope")
STATES = ("ready", "choosing", "posting", "posted", "failed")
# A re-save of the same answer replaces a `ready` or `failed` result, so its validated notes may carry (saved_notes). A
# `posted` or `posting` result belongs to a finished round: a new answer must not reuse its picks, so its notes are dropped.
RESAVE_STATES = frozenset({"ready", "failed"})
RECEIPT_KEYS = ("push", "replies", "description", "rerequest")
STATUS_NAMES = {
  "A": "added", "C": "added", "D": "removed", "M": "modified", "R": "renamed", "T": "modified",
}

PULL_REFERENCE = re.compile(r"([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})#([1-9][0-9]{0,9})")
SLUG_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]*")
RESULT_ID = re.compile(r"r-[0-9a-f]{12}")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
COMMIT_PREFIX = re.compile(r"[0-9a-f]{7,40}")
LOGIN = re.compile(r"[A-Za-z0-9-]{1,39}")
CHAT_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


class Stop(Exception):
  """Ends the command with an exit status and one sentence for whoever ran it."""

  code = EXIT_BAD_INPUT


class BadInput(Stop):
  code = EXIT_BAD_INPUT


class Refused(Stop):
  code = EXIT_REFUSED


class PostFailed(Stop):
  code = EXIT_FAILED


class CommandError(Exception):
  """A `gh` or `git` call failed. The message is safe to print: no credentials, one line."""


class WriteRefused(CommandError):
  """GitHub answered a write with a 4xx, so it was not applied. Any other failure (a 5xx, a timeout,
  a dropped connection) leaves it unknown whether the write landed or still will."""


NOT_CONFIRMED = (
  "The owner has not confirmed this Post in Möbius, or that confirmation was already used, so nothing was posted. "
  "Ask the owner to press Post in Contribute, then run this again."
)
CANNOT_CONFIRM = (
  "Post is off for now: this Möbius cannot yet confirm that the owner pressed it, and the approval file alone is not proof "
  "because the agent can write it. Nothing was posted; post --dry-run still shows the plan."
)


# --- running programs -------------------------------------------------------------------


def scrub(raw: bytes | str, limit: int = 400) -> str:
  """One printable line from a program's output, with any credential inside a URL hidden."""
  text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
  text = re.sub(r"(://)[^/@\s]+@", r"\1***@", text)
  return " ".join(text.split())[:limit] or "no details"


def run(
  command: list[str], stdin: bytes | None = None, timeout: int = GH_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
  """Run one program, never through a shell. A missing program or a timeout is a CommandError."""
  env = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",  # fail instead of waiting for a password nobody can type
    "GIT_LITERAL_PATHSPECS": "1",  # a changed file's name is a name, never a glob
    "GIT_OPTIONAL_LOCKS": "0",  # `git status` in the agent's copy must not touch its index
  }
  feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
  try:
    return subprocess.run(command, capture_output=True, timeout=timeout, env=env, **feed)
  except subprocess.TimeoutExpired as error:
    raise CommandError(f"{command[0]} did not finish within {timeout} seconds") from error
  except OSError as error:
    raise CommandError(f"could not run {command[0]} ({error.strerror or error})") from error


def git(repo: Path, *args: str, timeout: int = GIT_TIMEOUT) -> str:
  done = run(["git", "-C", str(repo), *args], timeout=timeout)
  if done.returncode != 0:
    raise CommandError(f"git {args[0]} failed: {scrub(done.stderr)}")
  return done.stdout.decode("utf-8", "replace")


def refused_by_github(stderr: bytes) -> bool:
  """Whether `gh` reported a 4xx: its first error line ends "(HTTP 422)". A 408 is a timeout, not a refusal."""
  first_line = stderr.decode("utf-8", "replace").strip().split("\n", 1)[0]
  status = re.search(r"\(HTTP ([0-9]{3})\)\s*$", first_line)
  return bool(status) and 400 <= int(status[1]) < 500 and status[1] != "408"


def gh_api(path: str, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
  """The one door to GitHub. A body travels on standard input, so any text reaches GitHub
  exactly as stored, whatever quotes, newlines or Unicode it holds."""
  command = ["gh", "api", path]
  if method != "GET":
    command = ["gh", "api", "-X", method, path, "--input", "-"]
  stdin = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
  done = run(command, stdin=stdin)
  if done.returncode != 0:
    failure = WriteRefused if method != "GET" and refused_by_github(done.stderr) else CommandError
    raise failure(f"GitHub did not accept {method} {path}: {scrub(done.stderr or done.stdout)}")
  text = done.stdout.decode("utf-8", "replace").strip()
  if not text:
    return None
  try:
    return json.loads(text)
  except ValueError as error:
    raise CommandError(f"GitHub's answer to {method} {path} was not JSON") from error


def utc_now() -> str:
  return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def counted(number: int, noun: str, plural: str | None = None) -> str:
  return f"{number} {noun if number == 1 else plural or noun + 's'}"


# --- which PR, and where its files live -------------------------------------------------


@dataclass(frozen=True)
class PullRef:
  repo: str
  number: int

  @property
  def slug(self) -> str:
    owner, name = self.repo.lower().split("/")
    return f"{owner}__{name}__{self.number}"

  def __str__(self) -> str:
    return f"{self.repo}#{self.number}"


def parse_pull(reference: str) -> PullRef:
  match = PULL_REFERENCE.fullmatch(reference)
  names = match.groups()[:2] if match else ()
  if not names or any(".." in name or not SLUG_NAME.fullmatch(name.lower()) for name in names):
    raise BadInput("--pr must look like owner/repo#123 (letters, digits, '.', '_' and '-', no '..').")
  return PullRef(f"{match[1]}/{match[2]}", int(match[3]))


@dataclass(frozen=True)
class Store:
  """Where the app keeps results, bundles, decisions and picks (respond-result.md, "Where things live")."""

  root: Path

  def result_file(self, pull: PullRef) -> Path:
    return self.root / "respond-results" / f"{pull.slug}.json"

  def lock_file(self, pull: PullRef) -> Path:
    return self.root / "respond-results" / f"{pull.slug}.lock"

  def bundle_file(self, result_id: str) -> Path:
    return self.root / "respond-results" / f"{result_id}.bundle"

  def decision_file(self, pull: PullRef) -> Path:
    return self.root / "respond-decisions" / f"{pull.slug}.json"

  def picks_file(self, pull: PullRef) -> Path:
    return self.root / "respond-choices" / f"{pull.slug}.json"

  def screenshot_dir(self, result_id: str) -> Path:
    return self.root / "respond-screenshots" / result_id


def open_store() -> Store:
  override = os.environ.get("RESPOND_APP_DIR")
  if override:
    return Store(Path(override).absolute())
  try:
    return Store(find_ledger().parent)
  except (OSError, RuntimeError, sqlite3.Error) as error:
    raise BadInput(f"Cannot find the Contribute app's storage ({scrub(str(error), 120)}).") from error


@contextlib.contextmanager
def locked(store: Store, pull: PullRef) -> Iterator[None]:
  """One respond_result command at a time per PR, so a second `post` can never repeat a step.
  The lock belongs to the process, so a crashed run leaves nothing behind to clear."""
  path = store.lock_file(pull)
  path.parent.mkdir(parents=True, exist_ok=True)
  with open(path, "a") as handle:
    try:
      fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
      raise Refused(f"Another respond_result command is working on {pull}; wait for it to finish.") from error
    yield


def read_json(path: Path) -> Any:
  """The parsed file, or None when it does not exist. Raises ValueError when it is not JSON."""
  try:
    return json.loads(path.read_text(encoding="utf-8"))
  except FileNotFoundError:
    return None


def write_bytes_atomic(path: Path, data: bytes) -> None:
  """Temporary file, then rename: a reader never sees half a file, and a crash keeps the old one."""
  path.parent.mkdir(parents=True, exist_ok=True)
  temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
  try:
    with open(temporary, "xb") as handle:
      handle.write(data)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(temporary, path)
  except BaseException:
    temporary.unlink(missing_ok=True)
    raise


def write_json_atomic(path: Path, value: Any) -> None:
  write_bytes_atomic(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


# --- the digest, shared with the app ----------------------------------------------------


def compute_digest(result: dict[str, Any]) -> str:
  """Binds what the owner read to what gets posted (respond-result.md, "digest"). The app never computes it:
  it passes the stored value into the owner's approval, and `post` recomputes it from the file before it acts."""
  content = {
    "v": RESULT_VERSION,
    "pr_head": result["pr"]["head_sha"],
    "tip": result["tip_sha"],
    "points": [{key: point[key] for key in POINT_KEYS} for point in result["points"]],
    "replies": [{key: reply[key] for key in REPLY_KEYS} for reply in result["replies"]],
    "description": result["description"],
    "rerequest": result["rerequest"],
    "commits": [commit["sha"] for commit in result["commits"]],
  }
  if result["description"] is not None:  # the text it replaces, so a reply-only result saved before keeps its digest
    content["pr_body"] = result["pr"].get("body")
  if result.get("screenshots"):  # only when there are some, so a result saved without them keeps its digest
    content["screenshots"] = [{"name": shot["name"], "sha256": shot["sha256"]} for shot in result["screenshots"]]
  if result.get("choices"):  # the questions the owner's picks answer, so picks cannot be carried to other questions
    content["choices"] = result["choices"]
  text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
  return hashlib.sha256(text.encode("utf-8")).hexdigest()


def recomputed_digest(result: dict[str, Any]) -> str | None:
  """The digest of what the file holds now, or None when it is too damaged to compute."""
  try:
    return compute_digest(result)
  except (KeyError, TypeError, UnicodeEncodeError):
    return None


# --- checking what the agent hands in ---------------------------------------------------


def text_field(value: Any, label: str, limit: int, blank: bool = False) -> str:
  if not isinstance(value, str):
    raise BadInput(f"{label} must be text.")
  if len(value) > limit:
    raise BadInput(f"{label} has {len(value)} characters; the limit is {limit}.")
  try:
    value.encode("utf-8")
  except UnicodeEncodeError:
    raise BadInput(f"{label} contains a lone surrogate, which is not valid Unicode text.") from None
  if not blank and not value.strip():
    raise BadInput(f"{label} must not be empty.")
  return value


def object_field(value: Any, label: str, keys: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict[str, Any]:
  if not isinstance(value, dict):
    raise BadInput(f"{label} must be a JSON object with {', '.join(keys)}.")
  missing = [key for key in keys if key not in value]
  unknown = [key for key in value if key not in keys + optional]
  if missing:
    raise BadInput(f"{label} is missing {', '.join(missing)}.")
  if unknown:
    raise BadInput(f"{label} has unknown keys: {', '.join(unknown)}.")
  return value


def list_field(value: Any, label: str, limit: int) -> list[Any]:
  if not isinstance(value, list):
    raise BadInput(f"{label} must be a list.")
  if len(value) > limit:
    raise BadInput(f"{label} has {len(value)} entries; the limit is {limit}.")
  return value


def point_entry(value: Any, label: str) -> dict[str, Any]:
  point = object_field(value, label, POINT_KEYS, OPTIONAL_POINT_KEYS)
  if point["ending"] not in ENDINGS:
    raise BadInput(f"{label}.ending must be one of {', '.join(ENDINGS)}.")
  commit = point["commit"]
  if commit is not None and not (isinstance(commit, str) and COMMIT_PREFIX.fullmatch(commit.lower())):
    raise BadInput(f"{label}.commit must be null or at least 7 hex characters of one of your commits.")
  return {
    "reviewer": text_field(point["reviewer"], f"{label}.reviewer", MAX_REVIEWER),
    "title": text_field(point["title"], f"{label}.title", MAX_TITLE),
    "ending": point["ending"],
    "commit": commit.lower() if commit else None,
    "answer": text_field(point["answer"], f"{label}.answer", MAX_ANSWER),
    **({"choice": choices.parse_note(point["choice"], f"{label}.choice")} if "choice" in point else {}),
  }


def reply_entry(value: Any, label: str) -> dict[str, Any]:
  reply = object_field(value, label, REPLY_KEYS)
  target = reply["reply_to"]
  # `type(...) is int` keeps True/False out: JSON booleans are not comment ids.
  if target is not None and not (type(target) is int and 1 <= target <= MAX_SAFE_INTEGER):
    raise BadInput(f"{label}.reply_to must be null or a review-comment id (a whole number, at least 1).")
  return {"body": text_field(reply["body"], f"{label}.body", MAX_REPLY), "reply_to": target}


def logins_field(value: Any) -> list[str]:
  logins: list[str] = []
  for number, login in enumerate(list_field(value, "rerequest", MAX_LOGINS), 1):
    if not (isinstance(login, str) and LOGIN.fullmatch(login)):
      raise BadInput(f"rerequest[{number}] must be a GitHub login (letters, digits and '-', up to 39).")
    # Reviewers repeat across points; GitHub logins ignore case, and the list is sent once.
    if login.lower() not in {seen.lower() for seen in logins}:
      logins.append(login)
  return logins


def parse_input(path: Path) -> dict[str, Any]:
  """The agent's own part of a result, checked against every rule and cap of the contract."""
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
  except FileNotFoundError as error:
    raise BadInput(f"The input file {path} does not exist.") from error
  except (ValueError, RecursionError) as error:
    raise BadInput(f"The input file {path} is not valid UTF-8 JSON ({scrub(str(error), 120)}).") from error
  top = object_field(raw, "The input", INPUT_KEYS, OPTIONAL_INPUT_KEYS)
  points = list_field(top["points"], "points", MAX_POINTS)
  replies = [reply_entry(item, f"replies[{n}]") for n, item in enumerate(
    list_field(top["replies"], "replies", MAX_REPLIES), 1)]
  description = None if top["description"] is None else text_field(top["description"], "description", MAX_DESCRIPTION)
  try:
    pictures = shots.requested(top.get("screenshots", []),
      [reply["body"] for reply in replies] + ([description] if description is not None else []))
  except shots.ScreenshotError as error:
    raise BadInput(str(error)) from error
  try:
    proposal = {
      "points": [point_entry(item, f"points[{n}]") for n, item in enumerate(points, 1)],
      "replies": replies,
      "description": description,
      "rerequest": logins_field(top["rerequest"]),
      "tests": text_field(top["tests"], "tests", MAX_TESTS, blank=True),
      "screenshots": pictures,
      "choices": choices.parse_choices(top["choices"]) if "choices" in top else [],
    }
  except choices.ChoiceError as error:
    raise BadInput(str(error)) from error
  if proposal["choices"] and any("choice" in point for point in proposal["points"]):
    raise BadInput("A result that asks the owner to choose has no decided points yet: leave the \"choice\" notes for the result you save after they pick.")
  return proposal


def require_chat_id(option: str | None) -> str:
  chat_id = (option or os.environ.get("CHAT_ID") or "").strip()
  if not CHAT_ID.fullmatch(chat_id):
    raise BadInput("Pass --chat-id (or set CHAT_ID): Post must know which chat to message.")
  return chat_id


def check_respond_chat(chat_id: str) -> None:
  """Check the chat when available; source-chat linkage is gated at Post.

  The host's Respond delivery route can now wake a PR's recorded source chat
  after an exact owner grant. Save remains private and never treats a lookup
  failure as publication authority.
  """
  try:
    core = load_core()
    chat = core.api(f"/api/chats/{chat_id}?limit=1")
    if not isinstance(chat, dict) or "created_by_app_id" not in chat:
      raise ValueError("the answer names no owner of the chat")
    started_by_contribute = chat["created_by_app_id"] == find_app_id(core)
  except Exception as error:  # fail open, whatever the reason
    print(f"respond_result: could not check that Contribute started chat {chat_id} ({scrub(str(error), 120)}); saving anyway.", file=sys.stderr)
    return
  if not started_by_contribute:
    print(
      f"respond_result: chat {chat_id} is not a Contribute chat; Post needs its PR link and grant.",
      file=sys.stderr,
    )


def normalized(text: Any) -> str:
  return text.replace("\r\n", "\n").strip() if isinstance(text, str) else ""


def same_repository(facts: dict[str, Any]) -> bool:
  return str(facts["head_repo"]).lower() == str(facts["repo"]).lower()


def private_screenshots_problem(facts: dict[str, Any], pictures: list[Any]) -> str | None:
  """Why this PR cannot carry screenshots, or None. The images live in the PR's head repository, and private hosting is allowed
  only when the hosting repository is the PR's base repository (respond_screenshots, module note): everyone who can see a PR can
  read its base repository, but a private fork inherits only the base repository's team access. It is said here, from the PR
  GitHub just showed, before a file is stored or anything is written to GitHub."""
  if not pictures or facts.get("head_private") is not True or same_repository(facts):
    return None
  return (
    f"The PR's branch is in {facts['head_repo']}, a private fork, and GitHub shows its pictures only to people who can read "
    f"that fork, which not everyone who can see the PR in {facts['repo']} can, so screenshots cannot be attached to this PR."
  )


def screenshots_still_needed(result: dict[str, Any]) -> bool:
  """Whether some text that shows the screenshots is not out yet: a reply without a receipt (one that may be on its way included,
  since settling it needs its images proved) or a description without one. Once every such text is out, nothing needs the images."""
  if not result.get("screenshots"):
    return False
  receipts = result["receipts"]
  done = {receipt["index"] for receipt in receipts["replies"]}
  if any(index not in done and shots.references(reply["body"]) for index, reply in enumerate(result["replies"])):
    return True
  return result["description"] is not None and not receipts["description"] and bool(shots.references(result["description"]))


def private_hosting(facts: dict[str, Any]) -> bool:
  """Whether the images are linked for a private repository's own readers rather than publicly (respond_screenshots.pin).
  Only a private base repository reaches this with `head_private` set: a private fork is refused above."""
  return facts.get("head_private") is True and same_repository(facts)


def resolve_commit(prefix: str | None, commits: list[dict[str, str]], label: str) -> str | None:
  """A point's commit as a full SHA: the prefix must match exactly one commit of the range."""
  if prefix is None:
    return None
  matches = [commit["sha"] for commit in commits if commit["sha"].startswith(prefix)]
  if not matches:
    raise BadInput(f"{label}.commit {prefix} is not one of your commits on top of the PR head.")
  if len(matches) > 1:
    raise BadInput(f"{label}.commit {prefix} matches more than one of your commits; give more characters.")
  return matches[0]


# --- reading the PR and the agent's copy ------------------------------------------------


def read_pull(pull: PullRef) -> dict[str, Any]:
  """The PR's identity, state and head as GitHub shows them now."""
  data = gh_api(f"repos/{pull.repo}/pulls/{pull.number}")
  try:
    facts = {
      "repo": data["base"]["repo"]["full_name"],
      "number": data["number"],
      "state": data["state"],
      "body": data.get("body"),
      "head_sha": data["head"]["sha"],
      "head_ref": data["head"]["ref"],
      "head_repo": data["head"]["repo"]["full_name"],
      # True only when GitHub says so: an answer without the field decides nothing (private_screenshots_problem).
      "head_private": data["head"]["repo"].get("private") is True,
      "base_ref": data["base"]["ref"],
      "author": (data.get("user") or {}).get("login") or "",
    }
  except (KeyError, TypeError, AttributeError) as error:
    raise CommandError("GitHub's answer for the PR lacks its repositories, branches or head") from error
  if str(facts["repo"]).lower() != pull.repo.lower() or facts["number"] != pull.number:
    raise CommandError(f"GitHub says this is {facts['repo']}#{facts['number']}, not {pull}")
  if not (isinstance(facts["head_sha"], str) and FULL_SHA.fullmatch(facts["head_sha"])):
    raise CommandError("GitHub's answer for the PR has no usable head commit")
  return facts


@dataclass(frozen=True)
class Work:
  """What Git says about the agent's copy, on top of the PR head."""

  tip: str
  commits: list[dict[str, str]]
  files: list[dict[str, Any]]


def require_clean(repo: Path) -> None:
  # Untracked files count: a new file the agent forgot to `git add` would pass its tests
  # locally and then be missing from the commits that get pushed.
  status = git(repo, "status", "--porcelain=v1", "--untracked-files=all").splitlines()
  if status:
    raise BadInput(f"--repo-path has uncommitted changes (for example {status[0][3:]}); commit or remove them.")


def require_on_top(repo: Path, pr_head: str) -> None:
  done = run(["git", "-C", str(repo), "merge-base", "--is-ancestor", pr_head, "HEAD"], timeout=GIT_TIMEOUT)
  if done.returncode != 0:
    raise BadInput(f"The PR head {pr_head[:7]} is not an ancestor of HEAD: build on top of it and never rebase.")


def list_commits(repo: Path, pr_head: str) -> list[dict[str, str]]:
  """Oldest first. The title is the message's first line (git's %s would join a wrapped first paragraph)."""
  output = git(repo, "log", "-z", "--reverse", "--topo-order", "--format=%H%n%B", f"{pr_head}..HEAD")
  commits = []
  for record in filter(None, output.split("\0")):
    sha, _, message = record.lstrip("\n").partition("\n")
    title = message.split("\n", 1)[0].strip()
    if len(title) > MAX_COMMIT_TITLE:
      title = title[:MAX_COMMIT_TITLE - 1].rstrip() + "…"  # a label, cut for display: the SHA names the commit
    commits.append({"sha": sha, "title": title})
  if len(commits) > MAX_COMMITS:
    raise BadInput(
      f"There are {len(commits)} new commits; the limit is {MAX_COMMITS}. Split the work. "
      "A merge of upstream into a tracked PR cannot be split: stage it as an Update PR "
      "(contributing/branch.md, 'Updating an existing open PR')."
    )
  return commits


def parse_numstat(output: str) -> dict[str, tuple[int | None, int | None]]:
  """Lines added and removed per new path; (None, None) marks a binary file."""
  counts, entries = {}, iter(output.split("\0"))
  for entry in entries:
    if not entry:
      continue
    added, removed, path = entry.split("\t", 2)
    if not path:  # a rename: the next two entries are the old and the new path
      next(entries)
      path = next(entries)
    counts[path] = (None if added == "-" else int(added), None if removed == "-" else int(removed))
  return counts


def parse_name_status(output: str) -> list[tuple[str, str, str | None]]:
  """(status letter, path, previous path) for each changed file."""
  changes, entries = [], iter(output.split("\0"))
  for code in entries:
    if not code:
      continue
    if code[0] in "RC":
      previous = next(entries)
      changes.append((code[0], next(entries), previous))
    else:
      changes.append((code[0], next(entries), None))
  return changes


def file_patch(repo: Path, pr_head: str, paths: list[str]) -> str:
  """The hunks only, from the first `@@`: the format of GitHub's REST `patch`."""
  text = git(repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M", pr_head, "HEAD", "--", *paths)
  start = text.find("\n@@")  # header lines never start with "@@", so this is the first hunk
  return text[start + 1:] if start >= 0 else ""


def add_patches(repo: Path, pr_head: str, files: list[dict[str, Any]]) -> None:
  """A patch over a cap is left out whole, never cut: the owner must not read half a change."""
  used = 0
  for entry in files:
    if entry.get("binary"):
      continue
    paths = [entry["path"], entry["previous_path"]] if "previous_path" in entry else [entry["path"]]
    patch = file_patch(repo, pr_head, paths)
    if len(patch) > MAX_FILE_PATCH or used + len(patch) > MAX_ALL_PATCHES:
      entry.update(patch=None, patch_omitted=True)
    else:
      entry["patch"] = patch
      used += len(patch)


def changed_files(repo: Path, pr_head: str) -> list[dict[str, Any]]:
  counts = parse_numstat(git(repo, "diff", "--numstat", "-z", "-M", pr_head, "HEAD"))
  files = []
  for letter, path, previous in parse_name_status(git(repo, "diff", "--name-status", "-z", "-M", pr_head, "HEAD")):
    added, removed = counts.get(path, (0, 0))
    entry: dict[str, Any] = {"path": path, "status": STATUS_NAMES.get(letter, "modified")}
    if letter == "R":
      entry["previous_path"] = previous
    entry.update(added=added or 0, removed=removed or 0)
    if added is None:
      entry.update(patch=None, patch_omitted=True, binary=True)
    files.append(entry)
  if len(files) > MAX_FILES:
    raise BadInput(f"{len(files)} files changed; the limit is {MAX_FILES}. Split the work.")
  for entry in files:
    for name in (entry["path"], entry.get("previous_path") or ""):
      if len(name) > MAX_PATH:
        raise BadInput(f"A changed file's path has {len(name)} characters; the limit is {MAX_PATH}.")
  add_patches(repo, pr_head, files)
  return files


def inspect_work(repo: Path, pr_head: str) -> Work:
  require_clean(repo)
  tip = git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
  require_on_top(repo, pr_head)
  commits = list_commits(repo, pr_head)
  return Work(tip, commits, changed_files(repo, pr_head) if commits else [])


def create_bundle(repo: Path, bundle: Path, pr_head: str, tip: str) -> None:
  """The commits as a Git bundle: `post` pushes these very objects, so their SHAs never change."""
  try:
    git(repo, "bundle", "create", "-q", str(bundle), "HEAD", f"^{pr_head}")
    if f"{tip} HEAD" not in git(repo, "bundle", "list-heads", str(bundle)).splitlines():
      raise CommandError("the bundle does not end at HEAD")
  except CommandError:
    bundle.unlink(missing_ok=True)
    raise


# --- save --------------------------------------------------------------------------------


def build_result(
  pull: PullRef, chat_id: str, proposal: dict[str, Any], facts: dict[str, Any], work: Work,
  pictures: list[dict[str, Any]],
) -> dict[str, Any]:
  result_id = f"r-{secrets.token_hex(6)}"
  result: dict[str, Any] = {
    "version": RESULT_VERSION,
    "id": result_id,
    "repo": facts["repo"],
    "number": pull.number,
    "chat_id": chat_id,
    "created_at": utc_now(),
    "state": "choosing" if proposal["choices"] else "ready",
    "pr": {
      "head_sha": facts["head_sha"], "head_ref": facts["head_ref"],
      "base_ref": facts["base_ref"], "head_repo": facts["head_repo"],
      "body": facts["body"],  # the description the owner saw: Post replaces only this text (update_description)
    },
    "tip_sha": work.tip,
    "points": [
      {**point, "commit": resolve_commit(point["commit"], work.commits, f"points[{number}]")}
      for number, point in enumerate(proposal["points"], 1)
    ],
    "replies": proposal["replies"],
    "description": proposal["description"],
    "rerequest": proposal["rerequest"],
    "tests": proposal["tests"],
    **({"screenshots": pictures} if pictures else {}),
    **({"choices": proposal["choices"]} if proposal["choices"] else {}),
    "commits": work.commits,
    "files": work.files,
    "bundle": f"{result_id}.bundle" if work.commits else None,
    "digest": None,
    "receipts": {"push": None, "replies": [], "description": None, "rerequest": None, "sending": None},
    "error": None,
  }
  result["digest"] = compute_digest(result)
  return result


def store_pictures(folder: Path, pictures: list[dict[str, Any]], payloads: list[bytes]) -> None:
  folder.mkdir(parents=True, exist_ok=True)
  for picture, data in zip(pictures, payloads):
    write_bytes_atomic(folder / picture["name"], data)


def store_result(
  store: Store, pull: PullRef, result: dict[str, Any], repo: Path, payloads: list[bytes] | None = None,
) -> None:
  """Replace the PR's saved result. The new file is the commit point: the old bundle, screenshots and
  decision go only after it, and a decision never approves a result it does not name."""
  with locked(store, pull):
    try:
      previous = read_json(store.result_file(pull))
    except ValueError:
      previous = None  # an unreadable file cannot be mid-post: no process holds the lock
    if isinstance(previous, dict) and previous.get("state") == "posting":
      raise Refused(f"The earlier result for {pull} is being posted; save again once it has finished.")
    bundle = store.bundle_file(result["id"])
    if result["bundle"]:
      create_bundle(repo, bundle, result["pr"]["head_sha"], result["tip_sha"])
    pictures = store.screenshot_dir(result["id"])
    try:
      if payloads:
        store_pictures(pictures, result["screenshots"], payloads)
      write_json_atomic(store.result_file(pull), result)
    except BaseException:
      bundle.unlink(missing_ok=True)
      shutil.rmtree(pictures, ignore_errors=True)
      raise
    previous_id = previous.get("id") if isinstance(previous, dict) else None
    if isinstance(previous_id, str) and RESULT_ID.fullmatch(previous_id):
      store.bundle_file(previous_id).unlink(missing_ok=True)
      shutil.rmtree(store.screenshot_dir(previous_id), ignore_errors=True)
    store.decision_file(pull).unlink(missing_ok=True)


def save_summary(result: dict[str, Any]) -> str:
  omitted = sum(1 for entry in result["files"] if entry.get("patch_omitted"))
  counts = [
    counted(len(result["points"]), "point"), counted(len(result["replies"]), "reply", "replies"),
    counted(len(result["commits"]), "commit"), counted(len(result["files"]), "file"),
  ]
  extras = [
    "the description will be replaced" if result["description"] is not None else "",
    f"{counted(len(result.get('screenshots') or []), 'screenshot')} will be added to it" if result.get("screenshots") else "",
    f"a new review will be asked of {', '.join(result['rerequest'])}" if result["rerequest"] else "",
    f"{counted(omitted, 'patch', 'patches')} left out (binary or over a cap)" if omitted else "",
  ]
  if result["state"] == "choosing":
    waiting = counted(len(result["choices"]), "question")
    return "\n".join([
      f"Saved result {result['id']} for {result['repo']}#{result['number']}, waiting for the owner's choices. Nothing was posted.",
      ", ".join(counts) + f"; {waiting} for the owner.",
      "Stop now. Contribute shows the questions in the PR's Review tab and sends this chat a message when the owner has picked.",
    ])
  return "\n".join([
    f"Saved result {result['id']} for {result['repo']}#{result['number']}. Nothing was posted.",
    ", ".join(counts) + "".join(f"; {extra}" for extra in extras if extra) + ".",
    "Open the PR in Contribute and press Post.",
  ])


def saved_result(store: Store, pull: PullRef) -> Any:
  """The result now saved for this PR, or None when there is none or it cannot be read."""
  try:
    return read_json(store.result_file(pull))
  except ValueError:
    return None


def was_discarded(result: Any, decision: Any) -> bool:
  """The owner's saved decision discarded exactly this result (matched by id and digest, as approval_problem pairs them).
  A discarded answer is abandoned, so neither its picks nor its notes carry to the next answer the PR asks for."""
  return (isinstance(result, dict) and isinstance(decision, dict) and decision.get("decision") == "discarded"
          and decision.get("result_id") == result.get("id") and decision.get("digest") == result.get("digest"))


def picks_on(result: Any, store: Store, pull: PullRef, decision: Any = None) -> list[dict[str, Any]] | None:
  """The owner's picks for `result`, or None when they have made none (respond_choices.picks_for) or discarded it."""
  if was_discarded(result, decision):
    return None
  try:
    return choices.picks_for(result, read_json(store.picks_file(pull)))
  except ValueError:
    return None


def saved_picks(store: Store, pull: PullRef) -> list[dict[str, Any]] | None:
  """The owner's picks for the result now saved for this PR, or None when they have made none (respond_choices.picks_for)."""
  result = saved_result(store, pull)
  return picks_on(result, store, pull, read_decision(store, pull))


def saved_notes(result: Any, decision: Any = None) -> list[dict[str, Any]]:
  """The `choice` notes on the result a re-save replaces, each validated when first saved, so an identical note may be
  re-saved unchanged (respond_choices.check_notes). Only a `ready` or `failed` result the owner has not discarded carries.
  A `posted` or `posting` result ends its round, and a discarded result is abandoned — its next save is a new answer, not a
  re-save — so neither carries, and an earlier round's pick can never reappear on a new point."""
  if not isinstance(result, dict) or result.get("state") not in RESAVE_STATES or was_discarded(result, decision):
    return []
  return [point["choice"] for point in result.get("points", [])
          if isinstance(point, dict) and isinstance(point.get("choice"), dict)]


def save_command(args: argparse.Namespace) -> int:
  pull = parse_pull(args.pr)
  chat_id = require_chat_id(args.chat_id)
  check_respond_chat(chat_id)
  proposal = parse_input(args.input)
  store = open_store()
  try:
    facts = read_pull(pull)
    if facts["state"] != "open":
      raise BadInput(f"{pull} is {facts['state']}, not open, so there is nothing to respond to.")
    if facts["author"].lower() in (login.lower() for login in proposal["rerequest"]):
      raise BadInput(f"rerequest includes {facts['author']}, the PR's author, whom GitHub cannot ask to review it.")
    problem = private_screenshots_problem(facts, proposal["screenshots"])
    if problem:
      raise BadInput(
        f"{problem} Nothing was saved. Save again without \"screenshots\" and without their references, and say in a "
        "reply or the description that the screenshots could not be attached because the PR's branch is in a private fork."
      )
    work = inspect_work(args.repo_path, facts["head_sha"])
    if not work.commits and not proposal["replies"] and not proposal["choices"]:
      raise BadInput("There is nothing to show: no new commits, no replies and no questions for the owner.")
    prior, decision = saved_result(store, pull), read_decision(store, pull)
    choices.check_notes(proposal["points"], picks_on(prior, store, pull, decision), saved_notes(prior, decision))
    pictures, payloads = shots.read_all(proposal["screenshots"])
    result = build_result(pull, chat_id, proposal, facts, work, pictures)
    store_result(store, pull, result, args.repo_path, payloads)
  except (CommandError, shots.ScreenshotError, choices.ChoiceError) as error:
    raise BadInput(str(error)) from error
  print(save_summary(result))
  return 0


# --- show ---------------------------------------------------------------------------------


def shape_problem(result: Any, pull: PullRef) -> str | None:
  """What makes a stored result unfit to act on. The digest separately guards its content."""
  if not isinstance(result, dict) or result.get("version") != RESULT_VERSION:
    return "it is not a version 1 result"
  pr, receipts = result.get("pr"), result.get("receipts")
  if not (isinstance(result.get("id"), str) and RESULT_ID.fullmatch(result["id"])):
    return "its id is malformed"
  if result.get("state") not in STATES or not isinstance(result.get("digest"), str):
    return "its state or digest is missing"
  if str(result.get("repo")).lower() != pull.repo.lower() or result.get("number") != pull.number:
    return "it belongs to another pull request"
  if not (isinstance(pr, dict) and isinstance(pr.get("head_ref"), str) and isinstance(pr.get("head_repo"), str)):
    return "its pull request details are missing"
  if not all(isinstance(sha, str) and FULL_SHA.fullmatch(sha) for sha in (pr.get("head_sha"), result.get("tip_sha"))):
    return "a commit id is malformed"
  if not (isinstance(receipts, dict) and all(key in receipts for key in RECEIPT_KEYS)
          and isinstance(receipts["replies"], list)):
    return "its receipts are missing"
  pictures = result.get("screenshots", [])
  if not (isinstance(pictures, list) and all(
      isinstance(shot, dict) and isinstance(shot.get("name"), str) and shots.NAME.fullmatch(shot["name"])
      and isinstance(shot.get("sha256"), str) and shots.SHA256.fullmatch(shot["sha256"]) for shot in pictures)):
    return "its screenshot list is malformed"
  return None


def load_result(store: Store, pull: PullRef) -> dict[str, Any]:
  try:
    result = read_json(store.result_file(pull))
  except ValueError as error:
    raise Refused(f"The saved result for {pull} cannot be read ({scrub(str(error), 120)}).") from error
  if result is None:
    raise Refused(f"No result is saved for {pull}.")
  problem = shape_problem(result, pull)
  if problem:
    raise Refused(f"The saved result for {pull} is not usable: {problem}.")
  return result


def read_decision(store: Store, pull: PullRef) -> dict[str, Any] | None:
  try:
    decision = read_json(store.decision_file(pull))
  except ValueError:
    return None
  return decision if isinstance(decision, dict) else None


def approval_problem(result: dict[str, Any], decision: dict[str, Any] | None) -> str | None:
  """Why the owner's decision does not approve exactly this result, or None when it does."""
  if decision is None:
    return "The owner has not approved this result: no decision is saved for the PR."
  if decision.get("result_id") != result["id"]:
    return "The saved decision is about a different result, so this one is not approved."
  if decision.get("digest") != result["digest"]:
    return "The saved decision approved different content (its digest differs), so this result is not approved."
  if decision.get("decision") != "approved":
    return f"The owner's decision for this result is {scrub(str(decision.get('decision')), 30)}, not approved."
  return None


def show_command(args: argparse.Namespace) -> int:
  pull = parse_pull(args.pr)
  store = open_store()
  result = load_result(store, pull)
  decision = read_decision(store, pull)
  shown = {**result, "files": [{k: v for k, v in entry.items() if k != "patch"} for entry in result["files"]]}
  report = {"approved": approval_problem(result, decision) is None, "decision": decision, "picks": saved_picks(store, pull), "result": shown}
  print(json.dumps(report, indent=2, ensure_ascii=False))
  return 0


# --- post ---------------------------------------------------------------------------------


def require_same_pull(result: dict[str, Any], facts: dict[str, Any], outcome: str = "nothing was posted") -> None:
  """The PR is still the one the owner approved. `outcome` says what the refusal leaves undone."""
  pr = result["pr"]
  if facts["state"] != "open":
    raise Refused(f"The PR is {facts['state']}, not open, so {outcome}.")
  # Once the push is receipted, GitHub's head is the tip; before that it is still the head the
  # work was built on, or the tip when a finished push lost its receipt (the push step then
  # finds nothing left to send and only records it).
  pushed = bool(result["receipts"]["push"])
  allowed = {result["tip_sha"]} if pushed else {pr["head_sha"], result["tip_sha"]}
  if facts["head_sha"] not in allowed:
    expected = f"this post pushed {result['tip_sha'][:7]}" if pushed else f"this result was built on {pr['head_sha'][:7]}"
    raise Refused(
      f"The PR moved: GitHub's head is {facts['head_sha'][:7]} but {expected}, so {outcome}. Ask for another Respond pass."
    )
  if facts["head_ref"] != pr["head_ref"] or str(facts["head_repo"]).lower() != pr["head_repo"].lower():
    raise Refused(f"The PR's head branch is not the one this result was built on, so {outcome}.")
  if facts["base_ref"] != pr["base_ref"]:
    raise Refused(
      f"The PR now targets {facts['base_ref']}, not {pr['base_ref']} as when this result was approved, so {outcome}."
    )


def require_postable(store: Store, pull: PullRef, result: dict[str, Any]) -> dict[str, Any]:
  """Steps 2 to 4 of the contract: the approval, the digest, then the PR on GitHub, whose facts it returns."""
  problem = approval_problem(result, read_decision(store, pull))
  if problem:
    raise Refused(problem)
  if recomputed_digest(result) != result["digest"]:
    raise Refused("The saved result no longer matches the digest the owner approved, so nothing was posted.")
  try:
    facts = read_pull(pull)
  except CommandError as error:
    raise Refused(f"Could not confirm the PR on GitHub ({error}), so nothing was posted.") from error
  require_same_pull(result, facts)
  # Screenshots still to be linked (a reply or the description that shows them is not out yet) from a head repository that is a
  # private fork now: the upload is the first write, and its images would be broken for some of the PR's readers, so the post
  # stops before it.
  problem = private_screenshots_problem(facts, result.get("screenshots") or []) if screenshots_still_needed(result) else None
  if problem:
    raise Refused(f"{problem} This run changed nothing on GitHub. Ask for another Respond pass that attaches no screenshots.")
  try:
    for shot in result.get("screenshots") or []:
      shots.approved_bytes(store.screenshot_dir(result["id"]), shot)
  except shots.ScreenshotError as error:
    raise Refused(f"{error} Nothing was posted.") from error
  needs_bundle = result["commits"] and not result["receipts"]["push"]
  if needs_bundle and not store.bundle_file(result["id"]).is_file():
    raise Refused("The saved commits (the bundle file) are missing, so nothing was posted.")
  return facts


def git_remote(head_repo: str) -> str:
  return os.environ.get("RESPOND_GIT_REMOTE") or f"https://github.com/{head_repo}.git"


def push_bundle(bundle: Path, remote: str, pr: dict[str, Any], tip: str, commits: list[str]) -> None:
  """Fast-forward the PR branch to `tip` with the saved objects, so every commit keeps its SHA
  (the replies quote them). Never forced: a branch that has moved is rejected by Git."""
  with tempfile.TemporaryDirectory(prefix="respond-push-") as scratch:
    work = Path(scratch)
    git(work, "init", "-q")
    # By SHA, not by branch: if the branch has moved on, its old head is still fetchable and
    # the push below is what rejects it, with Git's own explanation. With its history, not
    # shallow: a result that merged in the base needs commits older than the PR head.
    git(work, "fetch", "-q", remote, pr["head_sha"])
    git(work, "fetch", "-q", str(bundle), "HEAD:refs/respond/tip")
    if git(work, "rev-parse", "--verify", "refs/respond/tip^{commit}").strip() != tip:
      raise CommandError("the saved bundle does not end at the approved tip, so nothing was pushed")
    pushed = git(work, "rev-list", "--reverse", "--topo-order", f"{pr['head_sha']}..{tip}").split()
    if pushed != commits:
      raise CommandError("the saved bundle does not hold exactly the approved commits, so nothing was pushed")
    git(work, "push", "-q", remote, f"refs/respond/tip:refs/heads/{pr['head_ref']}")


def confirm_branch_head(head_repo: str, head_ref: str, tip: str) -> None:
  ref = gh_api(f"repos/{head_repo}/git/ref/heads/{quote(head_ref, safe='/')}")
  try:
    actual = ref["object"]["sha"]
  except (KeyError, TypeError):
    actual = None
  if actual != tip:
    raise CommandError(f"after the push GitHub shows {head_ref} at {str(actual)[:7]}, not at {tip[:7]}")


def await_pull_head(pull: PullRef, old_head: str, tip: str) -> None:
  """GitHub moves a PR's own head some seconds after its branch moves, so right after our push the PR can
  still name `old_head`. Wait out only that lag: any other head returns at once for the strict recheck to judge."""
  deadline = time.monotonic() + PULL_HEAD_SETTLE_SECONDS
  while read_pull(pull)["head_sha"] == old_head:
    if time.monotonic() >= deadline:
      raise CommandError(
        f"the commits are pushed (tip {tip[:7]}), but after {PULL_HEAD_SETTLE_SECONDS} seconds GitHub's PR "
        f"still shows {old_head[:7]}; try again in a minute"
      )
    time.sleep(PULL_HEAD_POLL_SECONDS)


def done_note(finished: Any) -> str:
  return " (already done)" if finished else ""


@dataclass
class Posting:
  """Step 6 of the contract: each step runs only when it has no receipt, and writes its receipt
  at once, so a second run carries on where the first stopped and repeats nothing."""

  store: Store
  pull: PullRef
  result: dict[str, Any]
  # The commit proven, in this run, to hold the approved images: the only commit a new reply or description links.
  screenshots_commit: str | None = None
  # The head repository is the PR's own private repository: the images are linked and proved for its readers (private_hosting).
  private: bool = False

  def persist(self) -> None:
    """Every write after a step is progress on the stamp the app reads (respond_lifecycle.py): a receipt or a `sending` note
    starts the app's 3 minutes without progress again."""
    lifecycle.stamp(self.result, "PROGRESS")
    write_json_atomic(self.store.result_file(self.pull), self.result)

  def move_to(self, state: str, move: str) -> None:
    """The post starts (BEGIN), or ends (POST_OK, POST_FAILED): the stamp moves while `state` still says where the result stood
    (ready, failed, or a post that went quiet), then the word follows, in the same write."""
    lifecycle.stamp(self.result, move)
    self.result["state"] = state
    write_json_atomic(self.store.result_file(self.pull), self.result)

  def push(self) -> None:
    result = self.result
    pr, tip, commits = result["pr"], result["tip_sha"], [commit["sha"] for commit in result["commits"]]
    if not commits or result["receipts"]["push"]:
      return
    if result.get("screenshots"):
      self.recheck()  # the upload came first, so the push is a step after the first
    remote = git_remote(pr["head_repo"])
    push_bundle(self.store.bundle_file(result["id"]), remote, pr, tip, commits)
    confirm_branch_head(pr["head_repo"], pr["head_ref"], tip)
    result["receipts"]["push"] = {"sha": tip, "at": utc_now()}
    self.persist()
    print(f"Pushed {counted(len(commits), 'commit')} to {pr['head_repo']}:{pr['head_ref']} (tip {tip[:7]}).")
    await_pull_head(self.pull, pr["head_sha"], tip)

  def recheck(self) -> dict[str, Any]:
    """The PR is read again right before a public step, so a PR that moved, was retargeted or was
    closed part-way through stops what is left. What already went out stays in the receipts."""
    try:
      facts = read_pull(self.pull)
    except CommandError as error:
      raise CommandError(f"could not confirm the PR on GitHub before this step ({error})") from error
    require_same_pull(self.result, facts, "the steps still to do were not posted")
    return facts

  def recheck_approval(self) -> None:
    """The owner's decision is read again before every step and before every reply, as the PR is before a public one: a Discard
    pressed while the post runs stops what is still to do. A step or reply already being sent may still arrive, and what went out
    stays in the receipts."""
    problem = approval_problem(self.result, read_decision(self.store, self.pull))
    if problem:
      raise CommandError(f"{problem.rstrip('.')}, so the steps still to do were not posted")

  def published_reply(self, index: int, since: str) -> str | None:
    """The link of the comment a reply that may have reached GitHub became, or None when none
    of the owner's comments says exactly that since the attempt began."""
    repo, number, reply = self.result["repo"], self.result["number"], self.result["replies"][index]
    me = str(gh_api("user").get("login", "")).lower()
    if not me:
      raise CommandError("GitHub did not say whose comments to look for")
    # Clocks differ a little: look from a minute before the attempt began.
    cutoff = (dt.datetime.fromisoformat(since.replace("Z", "+00:00")) - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    thread = reply["reply_to"]
    listing = (f"repos/{repo}/issues/{number}/comments" if thread is None else f"repos/{repo}/pulls/{number}/comments")
    attempt = self.result["receipts"].get("sending") or {}
    commit = attempt.get("screenshots_commit")
    if shots.references(reply["body"]) and not self.holds_approved(commit):
      raise CommandError("the original reply's screenshot links cannot be verified; its outcome stays unknown")
    wanted = normalized(self.published_text(reply["body"], commit))
    for page in range(1, MAX_LOOKUP_PAGES + 1):
      comments = gh_api(f"{listing}?per_page=100&since={cutoff}&page={page}")
      if not isinstance(comments, list):
        raise CommandError("GitHub's list of comments was not a list")
      for comment in comments:
        if not isinstance(comment, dict) or str((comment.get("user") or {}).get("login", "")).lower() != me:
          continue
        if thread is not None and comment.get("in_reply_to_id") != thread:
          continue
        if normalized(comment.get("body")) == wanted and str(comment.get("created_at", "")) >= cutoff:
          return str(comment.get("html_url") or "")
      if len(comments) < 100:
        return None
    raise CommandError("too many recent comments to tell whether the reply went out")

  def settle_unknown_reply(self) -> None:
    """A reply that was being sent when an earlier run ended (an answer lost, a timeout, a crash) stays
    unknown until GitHub shows it: found, it is receipted and never sent again. Not found is not "never
    sent": a request that timed out can still finish on GitHub after any one lookup, so the step stops and
    the reply is not sent. Only a refusal from GitHub (WriteRefused) clears the record without a receipt."""
    receipts = self.result["receipts"]
    attempt = receipts.get("sending")
    if not attempt:
      return
    if not (isinstance(attempt, dict) and isinstance(attempt.get("index"), int) and isinstance(attempt.get("at"), str)
            and 0 <= attempt["index"] < len(self.result["replies"])):
      raise CommandError("the record of the reply that was being sent is unreadable, so it was not sent again")
    index, total = attempt["index"], len(self.result["replies"])
    if all(receipt["index"] != index for receipt in receipts["replies"]):
      url = self.published_reply(index, attempt["at"])
      if url is None:
        raise CommandError(
          f"reply {index + 1} of {total} may still reach GitHub: its first attempt got no answer, none of your recent comments "
          "shows it yet, and it was not sent again. Check the PR: once the comment is there, trying again records it; "
          "if it never appears, post that reply by hand, then try again"
        )
      receipts["replies"].append({"index": index, "url": url, "at": utc_now()})
      print(f"Reply {index + 1} of {total} had reached GitHub already: {url or 'no link returned'}")
    receipts["sending"] = None
    self.persist()

  def upload_screenshots(self) -> None:
    result = self.result
    pictures = result.get("screenshots") or []
    if not screenshots_still_needed(result):
      return  # none, or every reply and description that links them is already out: nothing is left that needs them
    pr, claimed = result["pr"], result["receipts"].get("screenshots")
    # A receipt is a claim in a file outside the digest, so an earlier upload is reused only when its commit is proved again to
    # hold the approved bytes, the same way a new upload is.
    earlier = claimed.get("commit") if isinstance(claimed, dict) else None
    if self.holds_approved(earlier):
      self.screenshots_commit = earlier
      return
    commit = shots.publish(gh_api, pr["head_repo"], pr["head_ref"], result["id"], self.approved_payloads(), private=self.private)
    self.screenshots_commit = commit
    result["receipts"]["screenshots"] = {"commit": commit, "at": utc_now()}
    self.persist()
    print(f"Uploaded {counted(len(pictures), 'screenshot')} to {pr['head_repo']} ({shots.ASSETS_BRANCH}, commit {commit[:7]}).")

  def approved_payloads(self) -> list[tuple[dict[str, Any], bytes]]:
    folder = self.store.screenshot_dir(self.result["id"])
    return [(shot, shots.approved_bytes(folder, shot)) for shot in self.result.get("screenshots") or []]

  def holds_approved(self, commit: Any) -> bool:
    """Whether `commit` (a receipt's or a pending write's claim) holds the approved images: by anonymous public addresses, or
    for the PR's own private repository by the owner's read of its blob ids."""
    result, pr = self.result, self.result["pr"]
    if self.private:
      files = shots.asset_files(pr["head_ref"], result["id"], self.approved_payloads())
      return shots.holds(gh_api, pr["head_repo"], commit, files)
    return shots.serves_approved(pr["head_repo"], commit, pr["head_ref"], result["id"], result.get("screenshots") or [])

  def published_text(self, body: str, commit: str | None = None) -> str:
    """Resolve only approved image references, using the exact upload for this write."""
    if not shots.references(body):
      return body
    commit = commit or self.screenshots_commit
    if not commit:
      raise CommandError("the screenshots are not uploaded and proven yet, so the response would show broken images")
    result, pr = self.result, self.result["pr"]
    return shots.pin(body, result.get("screenshots") or [], pr["head_repo"], commit, pr["head_ref"], result["id"], self.private)

  def post_replies(self) -> None:
    repo, number, replies = self.result["repo"], self.result["number"], self.result["replies"]
    receipts = self.result["receipts"]
    self.settle_unknown_reply()
    for index, reply in enumerate(replies):
      if any(receipt["index"] == index for receipt in receipts["replies"]):
        continue
      self.recheck_approval()  # a Discard stops before the next reply, not only before the next stage
      self.recheck()
      path = (f"repos/{repo}/issues/{number}/comments" if reply["reply_to"] is None
              else f"repos/{repo}/pulls/{number}/comments/{reply['reply_to']}/replies")
      # Saved before the write: whatever happens to this process or the connection, the next run
      # knows this reply may be out and looks for it before sending anything.
      body = self.published_text(reply["body"])
      receipts["sending"] = {"index": index, "at": utc_now()}
      if shots.references(reply["body"]):
        receipts["sending"]["screenshots_commit"] = self.screenshots_commit
      self.persist()
      try:
        response = gh_api(path, "POST", {"body": body})
      except CommandError as error:
        if isinstance(error, WriteRefused):
          receipts["sending"] = None  # GitHub said no: the reply is known not to be out, so nothing is left to look for
          self.persist()
        raise CommandError(f"reply {index + 1} of {len(replies)}: {error}") from error
      url = response.get("html_url") if isinstance(response, dict) else None
      receipts["replies"].append({"index": index, "url": url if isinstance(url, str) else "", "at": utc_now()})
      receipts["sending"] = None
      self.persist()
      print(f"Posted reply {index + 1} of {len(replies)}: {url or 'no link returned'}")

  def update_description(self) -> None:
    """Replace the description only while GitHub still shows the text saved with the result (`pr.body`), so a maintainer's
    earlier edit is not overwritten (GitHub has no conditional write, so one made between this read and the PATCH still can
    be). A PATCH sets the same text however often it is sent, so a retry after a lost answer reads GitHub the same
    way: the approved text means it went out, the old text means it is sent again, and any other text stops."""
    result, receipts = self.result, self.result["receipts"]
    if result["description"] is None or receipts["description"]:
      return
    # The same comparison as a reply's recovery: GitHub may store the text with other line endings or outer whitespace.
    current = normalized(self.recheck().get("body"))
    pending = receipts.get("description_sending")
    if current != normalized(result["pr"].get("body")):
      commit = pending.get("screenshots_commit") if isinstance(pending, dict) else None
      if commit and shots.references(result["description"]) and not self.holds_approved(commit):
        raise CommandError("the original description's screenshot links cannot be verified; its outcome stays unknown")
      if current != normalized(self.published_text(result["description"], commit)):
        raise CommandError("the PR description changed on GitHub since this response was saved, so it was not replaced. "
                           "Read the new description and prepare a new response")
    else:
      body = self.published_text(result["description"])
      receipts["description_sending"] = {"at": utc_now(), "screenshots_commit": self.screenshots_commit}
      self.persist()
      try:
        gh_api(f"repos/{result['repo']}/pulls/{result['number']}", "PATCH", {"body": body})
      except WriteRefused:
        receipts["description_sending"] = None
        self.persist()
        raise
    receipts["description"] = {"at": utc_now()}
    receipts["description_sending"] = None
    self.persist()
    print("Updated the PR description.")

  def request_review(self) -> None:
    result = self.result
    if not result["rerequest"] or result["receipts"]["rerequest"]:
      return
    self.recheck()
    reviewers = list(result["rerequest"])
    gh_api(f"repos/{result['repo']}/pulls/{result['number']}/requested_reviewers", "POST", {"reviewers": reviewers})
    result["receipts"]["rerequest"] = {"at": utc_now(), "reviewers": reviewers}
    self.persist()
    print(f"Asked {', '.join(reviewers)} for a new review.")

  def fail(self, step: str, error: Exception) -> PostFailed:
    message = str(error) if isinstance(error, (CommandError, Stop, shots.ScreenshotError)) else f"unexpected {type(error).__name__}: {error}"
    self.result["error"] = {"step": step, "message": message}
    self.move_to("failed", "POST_FAILED")
    return PostFailed(
      f"Post stopped at the {step} step: {message.rstrip('. ')}. "
      "What was done is saved; run the same command again to continue."
    )

  def run(self) -> None:
    if any(self.result["receipts"].get(key) for key in (*RECEIPT_KEYS, "screenshots")):
      print("Resuming an earlier post: the steps already done are skipped.")
    self.result["error"] = None
    self.move_to("posting", "BEGIN")
    steps = (("screenshots", self.upload_screenshots), ("push", self.push), ("replies", self.post_replies),
             ("description", self.update_description), ("rerequest", self.request_review))
    for name, step in steps:
      try:
        self.recheck_approval()
        step()
      except Exception as error:
        raise self.fail(name, error) from error
      except BaseException:
        # Ctrl-C or an exit in the middle of a step: say so on the saved answer instead of leaving it on "posting".
        self.fail(name, CommandError("the post was interrupted"))
        raise
    self.move_to("posted", "POST_OK")
    print(f"Done: result {self.result['id']} for {self.pull} is posted.")


def plan_lines(result: dict[str, Any]) -> list[str]:
  pr, receipts, replies = result["pr"], result["receipts"], result["replies"]
  lines = []
  pictures = result.get("screenshots") or []
  if pictures:
    lines.append(
      f"upload {counted(len(pictures), 'screenshot')} to the {shots.ASSETS_BRANCH} branch of {pr['head_repo']}"
      f"{' (uploaded before; Post checks it again)' if receipts.get('screenshots') else ''}"
    )
  if result["commits"]:
    lines.append(
      f"push {counted(len(result['commits']), 'commit')} (tip {result['tip_sha'][:7]}) "
      f"to {pr['head_repo']}:{pr['head_ref']}{done_note(receipts['push'])}"
    )
  done = {receipt["index"] for receipt in receipts["replies"]}
  for index, reply in enumerate(replies):
    where = "a PR comment" if reply["reply_to"] is None else f"a reply in review thread {reply['reply_to']}"
    lines.append(f"post reply {index + 1} of {len(replies)} as {where}{done_note(index in done)}")
  if result["description"] is not None:
    lines.append(f"replace the PR description{done_note(receipts['description'])}")
  if result["rerequest"]:
    lines.append(f"ask {', '.join(result['rerequest'])} for a new review{done_note(receipts['rerequest'])}")
  return lines


def print_plan(pull: PullRef, result: dict[str, Any]) -> None:
  print(f"Dry run: result {result['id']} for {pull} is approved and the PR is unchanged. Nothing was changed.")
  print("Post would, in this order:")
  for number, line in enumerate(plan_lines(result), 1):
    print(f"  {number}. {line}")


def spend_owner_grant(result: dict[str, Any]) -> None:
  """Spend the owner's one-time confirmation of this Post, bound to this result and its digest (and to this chat, which Möbius
  takes from this run's own token). Any refusal, or any failure to ask (no core, no network, an older Möbius without the route),
  stops the post: it is never allowed on a guess."""
  body = {"repo": result["repo"], "number": result["number"], "result_id": result["id"], "digest": result["digest"]}
  try:
    core = load_core()
    core.api("/api/owner-grants/consume", method="POST",
             data={"app_id": find_app_id(core), "action": "respond_post", "body": body})
  except HTTPError as error:
    raise Refused(NOT_CONFIRMED if error.code == 403 else CANNOT_CONFIRM) from error
  except Exception as error:  # fail closed, whatever the reason
    raise Refused(CANNOT_CONFIRM) from error


def require_chosen(result: dict[str, Any], pull: PullRef) -> None:
  """A result that still asks the owner to choose is no answer yet: nothing in it is posted."""
  if result["state"] == "choosing":
    raise Refused(f"The result saved for {pull} is waiting for the owner's choices, so it cannot be posted. Nothing was posted.")


def post_command(args: argparse.Namespace) -> int:
  pull = parse_pull(args.pr)
  store = open_store()
  if not args.dry_run:
    # Before the lock, before any read of GitHub and before any write: a refused post leaves no trace. A result that is not the one
    # named, or is already posted, is answered below and does not use up the owner's confirmation.
    saved = load_result(store, pull)
    if saved["id"] == args.id and saved["state"] != "posted":
      require_chosen(saved, pull)
      spend_owner_grant(saved)
  # A dry run, or a PR with nothing saved, must leave no trace: not even a lock file.
  needs_lock = not args.dry_run and store.result_file(pull).exists()
  with locked(store, pull) if needs_lock else contextlib.nullcontext():
    result = load_result(store, pull)
    if result["id"] != args.id:
      raise Refused(f"The result saved for {pull} is {result['id']}, not {args.id}; it was replaced or the id is wrong.")
    if result["state"] == "posted":
      print(f"Result {result['id']} for {pull} is already posted; nothing to do.")
      return 0
    require_chosen(result, pull)
    facts = require_postable(store, pull, result)
    if args.dry_run:
      print_plan(pull, result)
    else:
      Posting(store, pull, result, private=private_hosting(facts)).run()
  return 0


# --- command line -------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  commands = parser.add_subparsers(dest="command", required=True)
  save = commands.add_parser("save", help="record the finished work for the owner to approve")
  save.add_argument("--pr", required=True, help="owner/repo#123")
  save.add_argument("--repo-path", required=True, type=Path, help="your private copy, with the work committed")
  save.add_argument("--input", required=True, type=Path, help="JSON file: points, replies, description, rerequest, tests, and optionally screenshots and choices")
  save.add_argument("--chat-id", help="the chat Post messages (default: $CHAT_ID)")
  save.set_defaults(run=save_command)
  show = commands.add_parser("show", help="print the saved result without patches, whether it is approved, and the owner's picks for its questions")
  show.add_argument("--pr", required=True, help="owner/repo#123")
  show.set_defaults(run=show_command)
  post = commands.add_parser("post", help="publish the approved result: the only command that does (needs the owner's confirmation in Möbius)")
  post.add_argument("--pr", required=True, help="owner/repo#123")
  post.add_argument("--id", required=True, help="the result id Contribute named")
  post.add_argument("--dry-run", action="store_true", help="check everything and print the plan, change nothing")
  post.set_defaults(run=post_command)
  return parser


def main(argv: list[str] | None = None) -> int:
  args = build_parser().parse_args(argv)
  try:
    return args.run(args)
  except Stop as stop:
    print(f"respond_result: {stop}", file=sys.stderr)
    return stop.code
  except OSError as error:
    print(f"respond_result: a file operation failed ({scrub(str(error), 200)}).", file=sys.stderr)
    if args.command == "post":
      print("If a step was under way, check the PR on GitHub before running post again.", file=sys.stderr)
    return EXIT_FAILED if args.command == "post" else EXIT_BAD_INPUT


if __name__ == "__main__":
  for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(errors="replace")  # a name the terminal cannot show must not crash a finished command
  raise SystemExit(main())
