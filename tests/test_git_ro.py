import os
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
                     # a + - or space after the % is the same placeholder
                     ["--format=%+G?"], ["--format=%-G?"], ["--format=% G?"], ["--pretty=tformat:%x20%+GS"],
                     # git takes a -- as these options' value and reads what follows as options
                     ["--decorate-refs", "--", "--show-signature"], ["--decorate-refs-exclude", "--", "-pO/dev/zero"],
                     ["-L", "--", "--output=/x"], ["-qL", "--", "--output=/x"], ["a", "--", "-O", "x"],
                     # re-merges write objects into the clone
                     ["--remerge-diff"], ["--diff-merges=remerge"], ["--diff-merges=R"], ["--diff-merges", "r"],
                     ["--text"]):  # an abbreviation of --textconv to the rule: -a is the same
            self.assertIsNotNone(git_ro.refusal(args), args)

    def test_what_it_lets_through(self):
        for args in ([], ["--oneline", "a..b"], ["-p", "--stat", "abc"], ["--format=%H %an %ct %s", "-5"],
                     ["-S", "FOO", "--pickaxe-all"], ["-G", "Opt"], ["-a"], ["--no-textconv", "--no-ext-diff"],
                     ["--first-parent", "--since=2026-11-01", "main"], ["HEAD:python/x.py"],
                     ["-L1,20:python/x.py"], ["a", "--", "python/x.py"], ["--diff-merges=first-parent", "-p"],
                     ["-S", "O3"], ["-G", "[-]O3"], ["--decorate-refs", "refs/tags/*"], ["--decorate-refs=v*"]):
            self.assertIsNone(git_ro.refusal(args), args)
        self.assertIn("-S O3", git_ro.refusal(["-S", "-O3"]))  # says how to search for it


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


class TestWithGit(unittest.TestCase):
    """git-ro as the agent runs it: a command line, in a clone."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.dir, True)
        self.run_git("init", "-q")
        self.run_git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c0")

    def run_git(self, *args):
        import subprocess
        return subprocess.run(["git", *args], cwd=self.dir, capture_output=True, text=True, check=True)

    def git_ro(self, *args):
        import subprocess
        return subprocess.run([sys.executable, str(ROOT / "scripts" / "git_ro.py"), *args], cwd=self.dir,
                              capture_output=True, text=True, timeout=60)

    def test_what_follows_a_swallowed_dashdash_never_reaches_git(self):
        out = self.dir.parent / f"{self.dir.name}-written"
        r = self.git_ro("log", "--decorate-refs", "--", f"--output={out}", "--format=tformat:x", "-1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("git-ro: refused: --output", r.stdout)
        self.assertFalse(out.exists())

    @unittest.skipUnless(os.name == "posix", "os.execvp replaces the process on POSIX only")
    def test_an_allowed_command_runs_git(self):
        r = self.git_ro("log", "--format=%s", "-1")
        self.assertEqual((r.returncode, r.stdout), (0, "c0\n"))


if __name__ == "__main__":
    unittest.main()
