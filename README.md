# git cl-stack

`git cl-stack` manages Chromium Gerrit CL stacks as chains of local Git
branches. It is a standalone companion to depot_tools and does not modify
`git cl`.

## Features

- Restore an open Gerrit CL stack as local branches.
- Display the stack containing the current branch.
- Rebase downstream branches after changing a parent CL.
- Upload the current branch and its descendants in stack order.
- Emit a Markdown guide that can be given to an LLM or coding agent.

## Requirements

- Python 3.10 or newer
- Git
- [depot_tools](https://chromium.googlesource.com/chromium/tools/depot_tools/)
  on `PATH`, including a configured and authenticated `git cl`

## Installation

The recommended installation uses `uv` or `pipx`. Both install the
`git-cl-stack` executable on `PATH`, which makes Git expose it as
`git cl-stack`.

### uv

```bash
uv tool install git+https://github.com/hjanuschka/cl-stack.git
```

Upgrade later with:

```bash
uv tool upgrade git-cl-stack
```

### pipx

```bash
pipx install git+https://github.com/hjanuschka/cl-stack.git
```

Upgrade later with:

```bash
pipx upgrade git-cl-stack
```

### pip

```bash
python3 -m pip install --user git+https://github.com/hjanuschka/cl-stack.git
```

Ensure the user scripts directory reported by pip is on `PATH`.

### Development checkout

```bash
git clone https://github.com/hjanuschka/cl-stack.git
cd cl-stack
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

Verify the installation:

```bash
git cl-stack --version
git cl-stack --help
```

## Usage

### Restore a stack from Gerrit

```bash
git cl-stack checkout 7998896
```

A Gerrit URL works too:

```bash
git cl-stack checkout \
  https://chromium-review.googlesource.com/c/chromium/tools/depot_tools/+/7998896
```

The command queries Gerrit's related-changes API and creates a branch chain
like this:

```text
origin/main
`- cl/7998801
   `- cl/7998842
      `- cl/7998896
```

Preview the operation first:

```bash
git cl-stack checkout --dry-run 7998896
```

Useful options:

```bash
# Choose the bottom branch's upstream.
git cl-stack checkout --base origin/main 7998896

# Choose another branch namespace.
git cl-stack checkout --branch-prefix feature/ 7998896

# Reset existing branches to their current Gerrit patchsets.
git cl-stack checkout --force 7998896
```

`--force` can discard local commits on existing stack branches.

### Show the local stack

```bash
git cl-stack tree
```

Example:

```text
Stack:
origin/main
`- cl/1001 (CL 1001)
   `- * cl/1002 (CL 1002)
      `- cl/1003 (CL 1003)
```

### Rebase downstream branches

After amending the current branch:

```bash
git cl-stack rebase
```

This rebases each descendant onto its parent in stack order.

### Upload branches

Upload the current branch and all descendants:

```bash
git cl-stack upload
```

Include ancestors, starting at the stack root:

```bash
git cl-stack upload --all
```

All other arguments are forwarded to `git cl upload`:

```bash
git cl-stack upload --all --send-mail
```

### Agent and LLM instructions

Print a Markdown guide suitable for an AI coding agent:

```bash
git cl-stack ai
```

Write it to a file:

```bash
git cl-stack ai --output CL_STACK_AGENT.md
```

The guide describes safe stack inspection, checkout, rebase, and upload
workflows, including which operations require user approval.

## How stacks are represented

Each local branch uses its parent stack branch as its configured Git upstream.
The bottom branch normally tracks `origin/main`. Gerrit issue metadata remains
in the standard `branch.<name>.gerritissue` configuration written by `git cl`.

`git cl-stack upload` and `git cl-stack rebase` follow these upstream links.
Although tree-shaped local relationships can be displayed and traversed,
Gerrit checkout intentionally accepts only linear related-change stacks.

## Development

Run the test suite with:

```bash
python3 -m unittest discover -s tests -v
```

Optional linting:

```bash
ruff check .
```

## License

BSD 3-Clause. See [LICENSE](LICENSE).
