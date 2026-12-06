"""Regression tests for the exact scope policy used by both workflows."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scope import backend_scope, changed_paths, group_scope


class ScopeTests(unittest.TestCase):
    def check(self, paths, *, full=True, dual=False, smoke=True, event="pull_request"):
        result = backend_scope(event, paths)
        self.assertEqual(result["full"], full)
        self.assertEqual({m["python"] for m in result["matrix"]},
                         {"3.12", "3.13"} if dual else {"3.13"})
        self.assertEqual(len(result["matrix"]), 4 if dual else 2)
        self.assertEqual(result["compat_smoke"], smoke)

    def test_web_only(self):
        self.check(["web/src/App.tsx"], full=False, smoke=False)

    def test_backend_and_mixed(self):
        for paths in (["backend/packages/runtime/src/x.py"],
                      ["web/src/App.tsx", "backend/tests/test_x.py"],
                      ["deploy/compose/compose.yaml"], ["contracts/domain/v1/x.json"],
                      ["unexpected/path"]):
            with self.subTest(paths=paths):
                self.check(paths)

    def test_full_matrix(self):
        for path in ("backend/uv.lock", "backend/.python-version",
                     "backend/packages/browser/pyproject.toml",
                     "backend/packages/memory/requirements-test.txt",
                     ".github/workflows/backend.yml", ".github/ci/scope.py"):
            with self.subTest(path=path):
                self.check([path], dual=True, smoke=False)

    def test_fallback_and_manual(self):
        for paths in (None, []):
            self.check(paths, dual=True, smoke=False)
            self.assertTrue(all(group_scope("pull_request", paths).values()))
        for event in ("workflow_dispatch", "push"):
            self.check(["web/src/App.tsx"], dual=True, smoke=False, event=event)
        self.assertTrue(all(group_scope("workflow_dispatch", ["web/x"]).values()))

    def test_package_selection(self):
        self.assertEqual(group_scope("pull_request", ["backend/packages/browser/src/x.py"]),
                         {"browser": True, "context_memory": False,
                          "development": False, "automation": False})
        self.assertTrue(group_scope("pull_request", ["backend/packages/context/src/x.py"])["context_memory"])
        self.assertTrue(group_scope("pull_request", ["backend/packages/memory/src/x.py"])["context_memory"])
        self.assertTrue(group_scope("pull_request", ["backend/packages/domain/src/x.py"], smoke=True)["development"])
        self.assertFalse(any(group_scope("pull_request", ["web/x"]).values()))
        for path in (".github/ci/scope.py", ".github/workflows/package-isolation.yml", "backend/uv.lock"):
            self.assertTrue(all(group_scope("pull_request", [path]).values()))

    def test_diff_failure(self):
        for exc in (OSError("missing git"), subprocess.CalledProcessError(1, "git")):
            with patch("scope.subprocess.check_output", side_effect=exc):
                paths = changed_paths("base")
                self.assertIsNone(paths)
                self.check(paths, dual=True, smoke=False)
        self.assertIsNone(changed_paths(""))

    def test_real_git_deletion_and_rename(self):
        # --no-renames includes both sides, including a deleted backend source.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args):
                return subprocess.check_output(["git", "-C", temp, *args])
            git("init", "-q")
            git("config", "user.email", "ci@example.invalid")
            git("config", "user.name", "CI")
            old = root / "backend/packages/browser/src/x.py"
            old.parent.mkdir(parents=True)
            old.write_text("x = 1\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD").decode().strip()
            new = root / "web/x.py"
            new.parent.mkdir()
            old.rename(new)
            git("add", "-A")
            git("commit", "-qm", "move")
            original = subprocess.check_output
            with patch("scope.subprocess.check_output",
                       side_effect=lambda cmd: original([cmd[0], "-C", temp, *cmd[1:]])):
                paths = changed_paths(base)
            self.assertCountEqual(paths, ["backend/packages/browser/src/x.py", "web/x.py"])
            self.check(paths)
            self.assertTrue(group_scope("pull_request", paths)["browser"])


if __name__ == "__main__":
    unittest.main()
