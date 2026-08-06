import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cl_stack import cli

RELATED_CHANGES = {
    "changes": [
        {
            "_change_number": 1001,
            "status": "NEW",
            "subject": "Bottom change",
            "commit": {
                "commit": "aaa",
                "parents": [{"commit": "base"}],
            },
        },
        {
            "_change_number": 1002,
            "status": "NEW",
            "subject": "Middle change",
            "commit": {
                "commit": "bbb",
                "parents": [{"commit": "aaa"}],
            },
        },
        {
            "_change_number": 1003,
            "status": "NEW",
            "subject": "Top change",
            "commit": {
                "commit": "ccc",
                "parents": [{"commit": "bbb"}],
            },
        },
    ]
}


class ParseChangeArgumentTest(unittest.TestCase):
    def test_number(self):
        self.assertEqual(cli.ChangeArgument(1234), cli._parse_change_argument("1234"))

    def test_gerrit_url(self):
        argument = cli._parse_change_argument(
            "https://chromium-review.googlesource.com/c/chromium/src/+/1234/7"
        )
        self.assertEqual(1234, argument.issue)
        self.assertEqual("chromium-review.googlesource.com", argument.hostname)

    def test_crrev_url(self):
        argument = cli._parse_change_argument("https://crrev.com/c/1234")
        self.assertEqual(1234, argument.issue)
        self.assertEqual("chromium-review.googlesource.com", argument.hostname)

    def test_invalid_url(self):
        with self.assertRaises(cli.ClStackError):
            cli._parse_change_argument("not-a-change")


class RelatedChangesTest(unittest.TestCase):
    @mock.patch.object(cli, "_gerrit_json", return_value=RELATED_CHANGES)
    def test_orders_linear_stack(self, gerrit_json):
        changes = cli._related_changes_in_stack("review.example.com", 1002)
        self.assertEqual([1001, 1002, 1003], [c["_change_number"] for c in changes])
        gerrit_json.assert_called_once_with(
            "review.example.com", "/changes/1002/revisions/current/related"
        )

    @mock.patch.object(cli, "_gerrit_json")
    def test_rejects_branching_stack(self, gerrit_json):
        related = json.loads(json.dumps(RELATED_CHANGES))
        related["changes"].append(
            {
                "_change_number": 1004,
                "status": "NEW",
                "commit": {
                    "commit": "ddd",
                    "parents": [{"commit": "aaa"}],
                },
            }
        )
        gerrit_json.return_value = related
        with self.assertRaisesRegex(cli.ClStackError, "multiple child changes"):
            cli._related_changes_in_stack("review.example.com", 1003)

    @mock.patch.object(cli, "_gerrit_json", return_value={"changes": []})
    def test_requires_open_target(self, _gerrit_json):
        with self.assertRaisesRegex(cli.ClStackError, "could not find open change"):
            cli._related_changes_in_stack("review.example.com", 1003)

    @mock.patch.object(cli, "_gerrit_json")
    def test_adds_target_when_related_changes_is_empty(self, gerrit_json):
        gerrit_json.side_effect = [
            {"changes": []},
            {
                "_number": 1003,
                "status": "NEW",
                "subject": "Only change",
                "current_revision": "ccc",
                "revisions": {
                    "ccc": {
                        "commit": {"parents": [{"commit": "base"}]},
                    }
                },
            },
        ]
        changes = cli._related_changes_in_stack("review.example.com", 1003)
        self.assertEqual([1003], [change["_change_number"] for change in changes])


class StackAlgorithmsTest(unittest.TestCase):
    def test_descendants_are_preorder(self):
        children = {
            "one": ["two"],
            "two": ["three"],
            "three": ["four"],
        }
        self.assertEqual(
            [("two", "one"), ("three", "two"), ("four", "three")],
            cli._stack_descendants_preorder("one", children),
        )

    def test_ancestors_are_root_first(self):
        parent = {"two": "one", "three": "two"}
        self.assertEqual(
            ["one", "two"], cli._stack_ancestors_root_first("three", parent)
        )


class CommandTest(unittest.TestCase):
    @mock.patch.object(cli, "_branch_exists", return_value=False)
    @mock.patch.object(cli, "_default_base", return_value="origin/main")
    @mock.patch.object(cli, "_related_changes_in_stack")
    @mock.patch.object(cli, "_ensure_clean")
    @mock.patch.object(cli, "_gerrit_host", return_value="review.example.com")
    def test_checkout_dry_run(
        self,
        _gerrit_host,
        _ensure_clean,
        related_changes,
        _default_base,
        _branch_exists,
    ):
        related_changes.return_value = RELATED_CHANGES["changes"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = cli.main(["checkout", "--dry-run", "1003"])
        self.assertEqual(0, result)
        self.assertEqual(
            "Stack:\n"
            "origin/main\n"
            "`- cl/1001 (CL 1001) - Bottom change\n"
            "   `- cl/1002 (CL 1002) - Middle change\n"
            "      `- cl/1003 (CL 1003) - Top change\n"
            "\n"
            "create cl/1001 for CL 1001, upstream origin/main\n"
            "create cl/1002 for CL 1002, upstream cl/1001\n"
            "create cl/1003 for CL 1003, upstream cl/1002\n",
            output.getvalue(),
        )

    @mock.patch.object(
        cli, "_branch_exists", side_effect=lambda branch: branch == "cl/1001"
    )
    @mock.patch.object(cli, "_default_base", return_value="origin/main")
    @mock.patch.object(cli, "_related_changes_in_stack")
    @mock.patch.object(cli, "_ensure_clean")
    @mock.patch.object(cli, "_gerrit_host", return_value="review.example.com")
    def test_checkout_refuses_existing_branch(
        self,
        _gerrit_host,
        _ensure_clean,
        related_changes,
        _default_base,
        _branch_exists,
    ):
        related_changes.return_value = RELATED_CHANGES["changes"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = cli.main(["checkout", "1003"])
        self.assertEqual(1, result)
        self.assertIn(
            "Refusing to overwrite existing branch(es): cl/1001", output.getvalue()
        )

    def test_ai_prints_markdown(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = cli.main(["ai"])
        self.assertEqual(0, result)
        self.assertTrue(output.getvalue().startswith("# `git cl-stack` agent guide"))
        self.assertIn("explicit user approval", output.getvalue())

    def test_ai_writes_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "guide.md"
            with contextlib.redirect_stdout(io.StringIO()):
                result = cli.main(["ai", "--output", str(output_path)])
            self.assertEqual(0, result)
            self.assertEqual(cli.AI_GUIDE, output_path.read_text(encoding="utf-8"))

    def test_unknown_command(self):
        stderr = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = cli.main(["unknown"])
        self.assertEqual(2, result)
        self.assertIn("unknown command", stderr.getvalue())


class GitIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp_dir.name)
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test User")
        (self.repo / "file.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "file.txt")
        self._git("commit", "-q", "-m", "base")
        self._git("branch", "-M", "main")
        self._git("checkout", "-q", "-b", "cl/1001")
        self._git("branch", "--set-upstream-to", "main", "cl/1001")
        self._git("config", "branch.cl/1001.gerritissue", "1001")
        self._git("checkout", "-q", "-b", "cl/1002")
        self._git("branch", "--set-upstream-to", "cl/1001", "cl/1002")
        self._git("config", "branch.cl/1002.gerritissue", "1002")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def test_tree_from_real_repository(self):
        output = io.StringIO()
        old_cwd = os.getcwd()
        try:
            os.chdir(self.repo)
            with contextlib.redirect_stdout(output):
                result = cli.main(["tree"])
        finally:
            os.chdir(old_cwd)
        self.assertEqual(0, result)
        self.assertEqual(
            "Stack:\n"
            "origin/main\n"
            "`- main\n"
            "   `- cl/1001 (CL 1001)\n"
            "      `- * cl/1002 (CL 1002)\n",
            output.getvalue(),
        )


if __name__ == "__main__":
    unittest.main()
