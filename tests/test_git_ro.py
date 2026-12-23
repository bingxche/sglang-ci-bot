import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import git_ro  # noqa: E402


class TestRefusal(unittest.TestCase):
    def test_what_it_refuses(self):
        for args in (["-O/etc/passwd"], ["-O", "/etc/passwd"], ["-pO/dev/zero"], ["--stat", "-SFOO"],
                     ["--output=/tmp/x"], ["--output", "/tmp/x"], ["--outp=/tmp/x"], ["--output-indicator-new=+"],
                     ["--orderfile=/x"], ["--order=/x"], ["--git-dir=/x"], ["--work-tree=/x"], ["--exec-path=/x"],
                     ["--ext-diff"], ["--textconv"], ["--namespace=x"], ["--contents=/x"], ["--no-index"],
                     ["--show-signature"], ["--format=%h %G?"], ["--pretty=format:%GK"],
                     ["--text"]):  # an abbreviation of --textconv to the rule: -a is the same
            self.assertIsNotNone(git_ro.refusal(args), args)

    def test_what_it_lets_through(self):
        for args in ([], ["--oneline", "a..b"], ["-p", "--stat", "abc"], ["--format=%H %an %ct %s", "-5"],
                     ["-S", "FOO", "--pickaxe-all"], ["-G", "Opt"], ["-a"], ["--no-textconv", "--no-ext-diff"],
                     ["--first-parent", "--since=2026-11-01", "main"], ["HEAD:python/x.py"],
                     ["-L1,20:python/x.py"], ["a", "--", "-O", "--output=x", "%G"]):  # paths, after --
            self.assertIsNone(git_ro.refusal(args), args)


class TestMain(unittest.TestCase):
    def run_main(self, argv):
        out = []
        with mock.patch("git_ro.os.execvp") as execvp, \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = git_ro.main(argv)
        return rc, "\n".join(out), execvp

    def test_it_runs_git_without_a_pager(self):
        _, out, execvp = self.run_main(["log", "--oneline", "a..b", "--", "python/"])
        execvp.assert_called_once_with("git", ["git", "--no-pager", "log", "--oneline", "a..b", "--", "python/"])
        self.assertEqual(out, "")

    def test_only_its_three_commands_and_no_option_before_them(self):
        for argv in ([], ["diff", "a", "/etc/passwd"], ["blame", "-S", "/x", "f"], ["grep", "-O", "x"],
                     ["-c", "core.pager=sh", "log"], ["--git-dir=/x", "log"], ["Log"]):
            rc, out, execvp = self.run_main(argv)
            self.assertEqual(rc, 1, argv)
            self.assertIn("runs only log, show, merge-base", out)
            execvp.assert_not_called()

    def test_a_refused_option_is_never_run_and_says_why(self):
        rc, out, execvp = self.run_main(["show", "-pO/dev/zero", "HEAD"])
        self.assertEqual(rc, 1)
        self.assertIn("refused: -pO/dev/zero", out)
        execvp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
