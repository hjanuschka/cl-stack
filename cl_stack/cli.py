# Copyright 2026 Helmut Januschka
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

__version__ = "0.1.0"


class ClStackError(Exception):
    pass


@dataclass(frozen=True)
class ChangeArgument:
    issue: int
    hostname: str | None = None


AI_GUIDE = """# `git cl-stack` agent guide

`git cl-stack` manages Gerrit CL stacks represented by local Git branches whose
upstream relationships form a chain.

## Requirements

- Run commands inside the relevant Git checkout.
- `git cl` from Chromium depot_tools must be installed and authenticated.
- Keep the working tree clean before `checkout` or `rebase`.

## Commands

### Inspect the local stack

```bash
git cl-stack tree
```

This prints the stack containing the current branch. The current branch is
marked with `*`. Run this before changing or uploading a stack.

### Restore a Gerrit stack

```bash
git cl-stack checkout <CL number or Gerrit URL>
```

The command queries Gerrit's related-changes API and creates a linear chain of
branches named `cl/<number>`. Useful options:

```bash
git cl-stack checkout --dry-run <CL>
git cl-stack checkout --base origin/main <CL>
git cl-stack checkout --branch-prefix work/ <CL>
git cl-stack checkout --force <CL>
```

Always use `--dry-run` first. `--force` resets existing stack branches to their
current Gerrit patchsets and can discard commits on those branches. Do not use
`--force` without explicit user approval.

### Rebase downstream branches

```bash
git cl-stack rebase
```

This rebases every descendant of the current branch, in order, then returns to
the original branch. If a rebase conflicts, resolve or abort it before running
other stack commands.

### Upload the stack

```bash
git cl-stack upload [git cl upload options]
git cl-stack upload --all [git cl upload options]
```

Without `--all`, this uploads the current branch and its descendants. With
`--all`, it also uploads ancestors, starting at the stack root. Options other
than `--all` are forwarded to `git cl upload`.

Uploading mutates Gerrit. Show the planned branches with `tree` and obtain
explicit user approval before running `upload`.

## Recommended agent workflow

1. Check `git status --short` and stop if the tree is unexpectedly dirty.
2. Run `git cl-stack tree` to understand branch relationships.
3. Make and test the requested change on the appropriate branch.
4. Run `git cl-stack rebase` after changing a parent branch.
5. Run tests on all affected branches.
6. Show the stack and ask before running `git cl-stack upload`.
"""


def _run(
    command: Sequence[str],
    *,
    check: bool = True,
    capture: bool = False,
    suppress_stderr: bool = False,
) -> subprocess.CompletedProcess[str]:
    stderr = subprocess.DEVNULL if suppress_stderr else None
    if capture:
        stderr = subprocess.PIPE if not suppress_stderr else subprocess.DEVNULL
    try:
        return subprocess.run(
            command,
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=stderr,
        )
    except FileNotFoundError as exc:
        raise ClStackError(f"command not found: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        rendered = " ".join(command)
        detail = (exc.stderr or "").strip() if capture else ""
        suffix = f": {detail}" if detail else ""
        raise ClStackError(
            f"command failed ({exc.returncode}): {rendered}{suffix}"
        ) from exc


def _git(
    *args: str, check: bool = True, capture: bool = False, suppress_stderr: bool = False
) -> subprocess.CompletedProcess[str]:
    return _run(
        ["git", *args],
        check=check,
        capture=capture,
        suppress_stderr=suppress_stderr,
    )


def _git_output(*args: str) -> str:
    return _git(*args, capture=True).stdout.strip()


def _ensure_clean(action: str) -> None:
    if _git_output("status", "--porcelain"):
        raise ClStackError(
            f"cannot {action} with a dirty working tree; commit or stash changes first"
        )


def _parse_change_argument(value: str) -> ChangeArgument:
    if value.isdigit():
        return ChangeArgument(int(value))

    shortcuts = {
        "https://crrev.com/c": "https://chromium-review.googlesource.com",
        "http://crrev.com/c": "https://chromium-review.googlesource.com",
        "https://crrev.com/i": "https://chrome-internal-review.googlesource.com",
        "http://crrev.com/i": "https://chrome-internal-review.googlesource.com",
    }
    for shortcut, replacement in shortcuts.items():
        if value.startswith(shortcut):
            value = replacement + value[len(shortcut) :]
            break

    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ClStackError("invalid CL number or Gerrit URL")

    part = parsed.fragment if parsed.path == "/" else parsed.path
    match = re.match(
        r"(?:/c(?:/.*/\+)?)?/(?P<issue>\d+)(?:/(?P<patchset>\d+)?/?)?$",
        part,
    )
    if not match:
        raise ClStackError("invalid CL number or Gerrit URL")
    return ChangeArgument(int(match.group("issue")), parsed.hostname)


def _normalize_remote_url(value: str) -> urllib.parse.ParseResult:
    if re.match(r"^[^/:]+@[^/:]+:", value):
        user_host, path = value.split(":", 1)
        value = f"ssh://{user_host}/{path}"
    return urllib.parse.urlparse(value)


def _gerrit_host() -> str:
    configured = _git(
        "config", "--get", "gerrit.host", check=False, capture=True
    ).stdout.strip()
    if configured and configured.lower() not in ("true", "false"):
        if "." not in configured:
            return f"{configured}.googlesource.com"
        return configured

    remote = _git_output("remote", "get-url", "origin")
    parsed = _normalize_remote_url(remote)
    host = parsed.hostname
    if not host:
        raise ClStackError("could not infer Gerrit host from the origin remote")
    if parsed.scheme == "sso" and "." not in host:
        host = f"{host}.googlesource.com"
    first, separator, rest = host.partition(".")
    if first.endswith("-review"):
        return host
    return f"{first}-review{separator}{rest}"


def _cookies_for_host(host: str) -> str | None:
    cookie_file = Path(os.environ.get("GIT_COOKIES_PATH", "~/.gitcookies")).expanduser()
    if not cookie_file.is_file():
        return None

    cookies: list[str] = []
    try:
        for line in cookie_file.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) != 7:
                continue
            domain, _include_subdomains, path, _secure, _expires, name, value = fields
            domain = domain.lstrip(".")
            if (host == domain or host.endswith(f".{domain}")) and path == "/":
                cookies.append(f"{name}={value}")
    except OSError:
        return None
    return "; ".join(cookies) or None


def _gerrit_json(host: str, path: str) -> dict:
    cookie = _cookies_for_host(host)
    prefixes = ["/a"] if cookie else [""]
    if cookie:
        prefixes.append("")

    last_error: Exception | None = None
    for prefix in prefixes:
        url = f"https://{host}{prefix}{path}"
        headers = {
            "Accept": "application/json",
            "User-Agent": f"git-cl-stack/{__version__}",
        }
        if prefix == "/a" and cookie:
            headers["Cookie"] = cookie
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                body = response.read().decode("utf-8")
            if body.startswith(")]}'"):
                body = body.split("\n", 1)[1]
            result = json.loads(body)
            if not isinstance(result, dict):
                raise ClStackError(f"unexpected Gerrit response from {host}")
            return result
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
        ) as exc:
            last_error = exc

    raise ClStackError(f"failed to query Gerrit at {host}: {last_error}")


def _related_changes_in_stack(host: str, issue: int) -> list[dict]:
    encoded_issue = urllib.parse.quote(str(issue), safe="")
    related = _gerrit_json(host, f"/changes/{encoded_issue}/revisions/current/related")
    changes = [
        change
        for change in related.get("changes", [])
        if change.get("_change_number") and change.get("status") == "NEW"
    ]
    if not any(int(change["_change_number"]) == issue for change in changes):
        detail = _gerrit_json(
            host,
            f"/changes/{encoded_issue}/detail?o=CURRENT_REVISION&o=CURRENT_COMMIT",
        )
        revision_hash = detail.get("current_revision")
        revision = detail.get("revisions", {}).get(revision_hash, {})
        if detail.get("status") == "NEW" and revision_hash:
            changes.append(
                {
                    "_change_number": detail.get("_number", issue),
                    "status": detail["status"],
                    "subject": detail.get("subject", ""),
                    "commit": {
                        "commit": revision_hash,
                        "parents": revision.get("commit", {}).get("parents", []),
                    },
                }
            )

    commit_to_change = {
        change["commit"]["commit"]: change
        for change in changes
        if change.get("commit", {}).get("commit")
    }
    target_commits = [
        commit
        for commit, change in commit_to_change.items()
        if int(change["_change_number"]) == issue
    ]
    if not target_commits:
        raise ClStackError(f"could not find open change {issue} in related changes")

    parents: dict[str, str] = {}
    children: dict[str, list[str]] = collections.defaultdict(list)
    neighbors: dict[str, set[str]] = collections.defaultdict(set)
    for commit, change in commit_to_change.items():
        parent_commit = next(
            (
                parent.get("commit")
                for parent in change.get("commit", {}).get("parents", [])
                if parent.get("commit") in commit_to_change
            ),
            None,
        )
        if parent_commit:
            parents[commit] = parent_commit
            children[parent_commit].append(commit)
            neighbors[commit].add(parent_commit)
            neighbors[parent_commit].add(commit)

    component: set[str] = set()
    pending = [target_commits[0]]
    while pending:
        commit = pending.pop()
        if commit in component:
            continue
        component.add(commit)
        pending.extend(neighbors[commit] - component)

    roots = [commit for commit in component if parents.get(commit) not in component]
    if len(roots) != 1:
        raise ClStackError(f"could not determine a linear stack for change {issue}")

    ordered = []
    commit: str | None = roots[0]
    while commit:
        ordered.append(commit_to_change[commit])
        next_commits = [
            child for child in children.get(commit, []) if child in component
        ]
        if len(next_commits) > 1:
            change_number = commit_to_change[commit]["_change_number"]
            raise ClStackError(
                f"change {change_number} has multiple child changes; "
                "checkout only supports linear stacks"
            )
        commit = next_commits[0] if next_commits else None
    return ordered


def _branch_exists(branch: str) -> bool:
    return (
        _git(
            "rev-parse",
            "--verify",
            f"refs/heads/{branch}",
            check=False,
            capture=True,
            suppress_stderr=True,
        ).returncode
        == 0
    )


def _default_base() -> str:
    result = _git(
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{u}",
        check=False,
        capture=True,
        suppress_stderr=True,
    )
    return (
        result.stdout.strip()
        if result.returncode == 0 and result.stdout.strip()
        else "origin/main"
    )


def _print_checkout_plan(plan: list[tuple[int, str, str, str]]) -> None:
    print("Stack:")
    if not plan:
        return
    print(plan[0][2])
    for index, (change_number, branch, _upstream, subject) in enumerate(plan):
        subject_text = f" - {subject}" if subject else ""
        print(f"{'   ' * index}`- {branch} (CL {change_number}){subject_text}")
    print()


def _command_checkout(args: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="git cl-stack checkout",
        description="Restore a linear Gerrit CL stack as local branches.",
    )
    parser.add_argument(
        "-f", "--force", action="store_true", help="overwrite existing stack branches"
    )
    parser.add_argument(
        "--branch-prefix",
        default="cl/",
        help="prefix for created branches (default: cl/)",
    )
    parser.add_argument("--base", help="upstream for the bottom branch")
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print the plan without changing Git",
    )
    parser.add_argument("change", help="CL number or Gerrit URL")
    options = parser.parse_args(args)

    change_argument = _parse_change_argument(options.change)
    _ensure_clean("restore a stack")
    host = change_argument.hostname or _gerrit_host()
    changes = _related_changes_in_stack(host, change_argument.issue)
    base = options.base or _default_base()

    plan: list[tuple[int, str, str, str]] = []
    previous = base
    for change in changes:
        change_number = int(change["_change_number"])
        branch = f"{options.branch_prefix}{change_number}"
        plan.append((change_number, branch, previous, change.get("subject", "")))
        previous = branch

    _print_checkout_plan(plan)
    existing = [branch for _, branch, _, _ in plan if _branch_exists(branch)]
    if existing and not options.force:
        print(f"Refusing to overwrite existing branch(es): {', '.join(existing)}")
        print("Use --force to reset them to the current Gerrit patchsets.")
        return 1

    if options.dry_run:
        for change_number, branch, upstream, _subject in plan:
            action = "reset" if _branch_exists(branch) else "create"
            print(f"{action} {branch} for CL {change_number}, upstream {upstream}")
        return 0

    for change_number, branch, upstream, _subject in plan:
        if _branch_exists(branch):
            print(f"Resetting {branch} to CL {change_number}")
            _git("checkout", branch)
        else:
            print(f"Creating {branch} for CL {change_number}")
            _git("checkout", "-b", branch, upstream)

        change_url = f"https://{host}/{change_number}"
        patch = _run(["git", "cl", "patch", "--force", change_url], check=False)
        if patch.returncode:
            return patch.returncode
        # `git cl patch --force` does `git reset --hard FETCH_HEAD`, so HEAD
        # now points at the Gerrit commit with its original parent chain.
        # If that parent differs from the planned upstream (e.g. the local
        # repo has a different history after a Chromium repo rewrite), the
        # branch is detached from the stack. Replay the CL commit onto
        # upstream so each branch is "<upstream> + CL commit".
        cl_sha = _git_output("rev-parse", "HEAD").strip()
        upstream_sha = _git_output("rev-parse", upstream).strip()
        parent = _run(
            ["git", "rev-parse", "--verify", "HEAD^"],
            check=False,
            capture=True,
            suppress_stderr=True,
        )
        parent_sha = parent.stdout.strip() if parent.returncode == 0 else ""
        if parent_sha != upstream_sha:
            print(
                f"CL {change_number}: Gerrit parent {parent_sha[:12] or '<root>'} "
                f"!= {upstream} {upstream_sha[:12]}, cherry-picking onto {upstream}"
            )
            _git("reset", "--hard", upstream)
            _git("cherry-pick", cl_sha)
        _git("branch", "--set-upstream-to", upstream, branch)

    if plan:
        _git("checkout", plan[-1][1])
        print(f"Restored {len(plan)} CL(s); checked out {plan[-1][1]}.")
    return 0


def _local_branch_upstreams() -> tuple[list[str], dict[str, str]]:
    output = _git_output(
        "for-each-ref",
        "--format=%(refname:short) %(upstream:short)",
        "refs/heads",
    )
    branches = []
    upstreams = {}
    for line in output.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        branches.append(tokens[0])
        if len(tokens) == 2:
            upstreams[tokens[0]] = tokens[1]
    return branches, upstreams


def _current_branch() -> str:
    branch = _git_output("branch", "--show-current")
    if not branch:
        raise ClStackError("cannot inspect a stack from detached HEAD")
    return branch


def _branch_issue(branch: str) -> str:
    return _git(
        "config",
        "--get",
        f"branch.{branch}.gerritissue",
        check=False,
        capture=True,
    ).stdout.strip()


def _local_stack_for_branch(
    branch: str,
) -> tuple[str, str, dict[str, list[str]], dict[str, str]]:
    branches, upstreams = _local_branch_upstreams()
    branch_set = set(branches)
    if branch not in branch_set:
        raise ClStackError(f"branch {branch} was not found in local branches")

    children: dict[str, list[str]] = collections.defaultdict(list)
    parent = {}
    for child, upstream in upstreams.items():
        if upstream in branch_set:
            children[upstream].append(child)
            parent[child] = upstream

    root = branch
    while parent.get(root):
        root = parent[root]
    base = upstreams.get(root, "origin/main")
    for child_list in children.values():
        child_list.sort()
    return root, base, children, parent


def _print_local_stack_tree(
    root: str, base: str, children: dict[str, list[str]], current: str
) -> None:
    print("Stack:")
    print(base)

    def visit(branch: str, depth: int) -> None:
        current_marker = "* " if branch == current else ""
        issue = _branch_issue(branch)
        issue_text = f" (CL {issue})" if issue else ""
        print(f"{'   ' * depth}`- {current_marker}{branch}{issue_text}")
        for child in children.get(branch, []):
            visit(child, depth + 1)

    visit(root, 0)


def _command_tree(args: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="git cl-stack tree", description="Print the current local stack."
    )
    parser.parse_args(args)
    current = _current_branch()
    root, base, children, _parent = _local_stack_for_branch(current)
    _print_local_stack_tree(root, base, children, current)
    return 0


def _stack_descendants_preorder(
    root: str, children: dict[str, list[str]]
) -> list[tuple[str, str]]:
    descendants = []

    def visit(branch: str) -> None:
        for child in children.get(branch, []):
            descendants.append((child, branch))
            visit(child)

    visit(root)
    return descendants


def _stack_ancestors_root_first(branch: str, parent: dict[str, str]) -> list[str]:
    ancestors = []
    while parent.get(branch):
        branch = parent[branch]
        ancestors.append(branch)
    ancestors.reverse()
    return ancestors


def _command_rebase(args: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="git cl-stack rebase",
        description="Rebase downstream stack branches onto the current branch.",
    )
    parser.parse_args(args)
    _ensure_clean("rebase a stack")
    current = _current_branch()
    _root, _base, children, _parent = _local_stack_for_branch(current)
    descendants = _stack_descendants_preorder(current, children)
    if not descendants:
        print(f"No downstream branches to rebase from {current}.")
        return 0

    for branch, upstream in descendants:
        print(f"Rebasing {branch} onto {upstream}")
        _git("checkout", branch)
        _git("rebase", upstream)
    _git("checkout", current)
    print(f"Rebased {len(descendants)} downstream branch(es).")
    return 0


def _command_upload(args: Sequence[str]) -> int:
    if list(args) in (["-h"], ["--help"]):
        print("Usage: git cl-stack upload [--all] [git cl upload args]")
        print()
        print("Upload the current branch and descendants. --all includes ancestors.")
        return 0

    include_ancestors = "--all" in args
    upload_args = [arg for arg in args if arg != "--all"]
    current = _current_branch()
    _root, _base, children, parent = _local_stack_for_branch(current)

    branches = []
    if include_ancestors:
        branches.extend(_stack_ancestors_root_first(current, parent))
    branches.append(current)
    branches.extend(
        branch for branch, _upstream in _stack_descendants_preorder(current, children)
    )

    failures = []
    try:
        for branch in branches:
            print(f"Uploading {branch}")
            checkout = _git("checkout", "-q", branch, check=False)
            if checkout.returncode:
                failures.append(branch)
                continue
            upload = _run(["git", "cl", "upload", *upload_args], check=False)
            if upload.returncode:
                failures.append(branch)
    finally:
        _git("checkout", "-q", current, check=False)

    if failures:
        print(f"Upload failed for: {', '.join(sorted(failures))}")
        return 1
    print(f"Uploaded {len(branches)} branch(es).")
    return 0


def _command_ai(args: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="git cl-stack ai",
        description="Print Markdown instructions for an LLM or coding agent.",
    )
    parser.add_argument("-o", "--output", help="write the guide to a file")
    options = parser.parse_args(args)
    if options.output:
        Path(options.output).write_text(AI_GUIDE, encoding="utf-8")
        print(f"Wrote {options.output}")
    else:
        print(AI_GUIDE, end="")
    return 0


def _print_help() -> None:
    print("Usage: git cl-stack <command> [args]")
    print()
    print("Commands:")
    print("  checkout <cl>  Restore a Gerrit CL stack as local branches")
    print("  tree           Print the local stack containing this branch")
    print("  rebase         Rebase downstream branches onto this branch")
    print("  upload         Upload this branch and downstream branches")
    print("  ai             Print Markdown guidance for LLMs and agents")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        _print_help()
        return 0
    if args[0] == "--version":
        print(f"git cl-stack {__version__}")
        return 0

    commands = {
        "checkout": _command_checkout,
        "tree": _command_tree,
        "rebase": _command_rebase,
        "upload": _command_upload,
        "ai": _command_ai,
    }
    command = commands.get(args[0])
    if not command:
        print(f"git cl-stack: unknown command: {args[0]}", file=sys.stderr)
        _print_help()
        return 2
    try:
        return command(args[1:])
    except ClStackError as exc:
        print(f"git cl-stack: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("git cl-stack: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
