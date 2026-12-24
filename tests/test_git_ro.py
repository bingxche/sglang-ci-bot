import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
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
            for command in ("log", "show", "diff", "blame"):
                self.assertIsNotNone(git_ro.refusal(args, command), (command, args))

    def test_what_it_lets_through(self):
        for args in ([], ["--oneline", "a..b"], ["-p", "--stat", "abc"], ["--format=%H %an %ct %s", "-5"],
                     ["-S", "FOO", "--pickaxe-all"], ["-G", "Opt"], ["-a"], ["--no-textconv", "--no-ext-diff"],
                     ["--first-parent", "--since=2026-11-01", "main"], ["HEAD:python/x.py"],
                     ["-L1,20:python/x.py"], ["a", "--", "python/x.py"], ["--diff-merges=first-parent", "-p"],
                     ["-S", "O3"], ["-G", "[-]O3"], ["--decorate-refs", "refs/tags/*"], ["--decorate-refs=v*"]):
            self.assertIsNone(git_ro.refusal(args), args)
        self.assertIn("-S O3", git_ro.refusal(["-S", "-O3"]))  # says how to search for it

    def test_blame_reads_no_file_but_the_one_it_blames(self):
        # blame -S <revs-file> prints a bad line ("bad graft data: <line>"), --ignore-revs-file its
        # first ("invalid object name: <line>"), --contents the whole file; blame takes
        # abbreviations of its own options (--conte=, --cont, --ignore-revs=).
        for args in (["-S", "/proc/self/environ", "f"], ["-S/x", "f"], ["-wS", "/x", "f"], ["-wS/x", "f"],
                     ["-L", "1,2", "-S", "/x", "--", "f"], ["--contents", "/x", "f"], ["--contents=/x", "f"],
                     ["--conte=/x", "f"], ["--cont", "/x", "f"], ["--con=/x", "f"], ["--ignore-revs-file", "/x", "f"],
                     ["--ignore-revs-file=/x", "f"], ["--ignore-revs=/x", "f"],
                     ["--output=/x", "f"], ["-pO/x", "f"], ["HEAD", "--", "-S/x"]):
            self.assertIsNotNone(git_ro.refusal(args, "blame"), args)
        for args in (["f"], ["--", "f"], ["HEAD", "--", "python/x.py"], ["-L", "120,140", "--", "python/x.py"],
                     ["-L120,140", "python/x.py"], ["-L", ":forward", "python/x.py"], ["-w", "-M", "-C", "-e", "f"],
                     ["--porcelain", "f"], ["--line-porcelain", "f"], ["--date=short", "f"], ["--reverse", "a..b", "f"],
                     ["--first-parent", "HEAD~5", "--", "f"], ["-s", "f"]):
            self.assertIsNone(git_ro.refusal(args, "blame"), args)
        # -S is only blame's revs file: log and diff take it as a string to search for.
        self.assertIsNone(git_ro.refusal(["-Sfoo"], "diff"))
        self.assertIn("-L 120,140", git_ro.refusal(["-L/Setup/,+5", "f"], "blame"))  # says what to do instead

    def test_diff_has_no_no_index(self):
        for args in (["--no-index", "a", "b"], ["--no-ind", "a", "b"], ["--no-", "a", "b"], ["a", "b", "--no-index"]):
            self.assertIsNotNone(git_ro.refusal(args, "diff"), args)
        for args in (["--cached"], ["--staged", "--stat"], ["HEAD~1", "HEAD", "--", "python/"], ["--name-only", "-R"],
                     ["--merge-base", "main"], ["-U10", "--no-color"], ["--no-indent-heuristic"]):
            self.assertIsNone(git_ro.refusal(args, "diff"), args)


class TestPaths(unittest.TestCase):
    """diff compares a path outside the clone as --no-index would; blame reads its file from the work tree."""

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "python"))

    def test_a_path_outside_the_clone_is_refused(self):
        for args in (["/proc/self/environ", "README.md"], ["README.md", "/etc/passwd"], ["../secret", "f"],
                     ["python/../../secret"], ["--", "../secret"], ["--", "/proc/self/environ"],
                     ["-p", "--", "-x/../../secret"], ["-S", "/proc/self/environ", "f"], ["HEAD", "--", "/x"],
                     ["/"], [os.path.dirname(self.root)]):
            self.assertIsNotNone(git_ro.path_refusal(args, self.root), args)

    def test_revisions_and_paths_in_the_clone_pass(self):
        for args in ([], ["--cached"], ["HEAD"], ["HEAD~1", "HEAD", "--", "python/x.py"], ["a..b"], ["a...b"],
                     ["HEAD:python/x.py"], ["HEAD:../x"], [":/fix the cache"], ["-S/proc/self/environ"],
                     ["-L", "120,140", "--", "python/x.py"], ["-L", ":forward", "python/x.py"],
                     [os.path.join(self.root, "python", "x.py")], ["python"], ["."], ["--", "-L1,2"]):
            self.assertIsNone(git_ro.path_refusal(args, self.root), args)

    def test_a_symlink_out_of_the_clone_is_refused(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        try:
            os.symlink(outside, os.path.join(self.root, "python", "link"), target_is_directory=True)
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"no symlinks here: {e}")
        for args in (["python/link"], ["--", "python/link/environ"], ["HEAD", "--", "python/link/x.py"]):
            self.assertIsNotNone(git_ro.path_refusal(args, self.root), args)


class TestTaskCommands(unittest.TestCase):
    """Every git-ro command the agents' task files tell them to run is let through."""

    TASKS = ("ci-autofix-review.md", "ci-autofix-shadow-review.md", "inferencex-daily-analysis.md")

    def test_the_commands_the_tasks_name_run(self):
        root = os.path.realpath(ROOT)
        seen = set()
        for task in self.TASKS:
            text = (ROOT / "agent" / "tasks" / task).read_text(encoding="utf-8")
            for command in re.findall(r"`(git-ro [^`]+)`", text):
                if "<command>" in command:
                    continue
                argv = shlex.split(re.sub(r"<[^>]+>", "python/x.py", command))[1:]
                self.assertIn(argv[0], git_ro.COMMANDS, command)
                self.assertIsNone(git_ro.refusal(argv[1:], argv[0]), command)
                if argv[0] in git_ro.PATH_COMMANDS:
                    self.assertIsNone(git_ro.path_refusal(argv[1:], root), command)
                seen.add(argv[0])
        # The reviewers are told to use each of these.
        self.assertTrue({"diff", "blame", "log", "show"} <= seen, seen)


class TestMain(unittest.TestCase):
    def run_main(self, argv, work_tree=True):
        out = []
        with mock.patch("git_ro.os.execvp") as execvp, \
                mock.patch("git_ro.in_work_tree", return_value=work_tree), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = git_ro.main(argv)
        return rc, "\n".join(out), execvp

    def test_it_runs_git_without_a_pager(self):
        _, out, execvp = self.run_main(["log", "--oneline", "a..b", "--", "python/"])
        execvp.assert_called_once_with("git", ["git", "--no-pager", "log", "--oneline", "a..b", "--", "python/"])
        self.assertEqual(out, "")
        _, out, execvp = self.run_main(["diff", "--cached"])
        execvp.assert_called_once_with("git", ["git", "--no-pager", "diff", "--cached"])
        _, out, execvp = self.run_main(["blame", "-L", "1,2", "--", "README.md"])
        execvp.assert_called_once_with("git", ["git", "--no-pager", "blame", "-L", "1,2", "--", "README.md"])

    def test_only_its_five_commands_and_no_option_before_them(self):
        for argv in ([], ["grep", "-O", "x"], ["status"], ["-c", "core.pager=sh", "log"], ["--git-dir=/x", "log"],
                     ["Log"], ["Diff"]):
            rc, out, execvp = self.run_main(argv)
            self.assertEqual(rc, 1, argv)
            self.assertIn("runs only log, show, merge-base, diff, blame", out)
            execvp.assert_not_called()

    def test_a_refused_option_is_never_run_and_says_why(self):
        for argv, why in ((["show", "-pO/dev/zero", "HEAD"], "refused: -pO/dev/zero"),
                          (["blame", "-S", "/x", "f"], "refused: -S"),
                          (["blame", "--conte=/x", "f"], "refused: --conte"),
                          (["diff", "/proc/self/environ", "README.md"], "refused: /proc/self/environ"),
                          (["diff", "--", "../x"], "refused: ../x")):
            rc, out, execvp = self.run_main(argv)
            self.assertEqual(rc, 1, argv)
            self.assertIn(why, out)
            execvp.assert_not_called()

    def test_diff_runs_only_in_a_work_tree(self):
        # Outside one, git diff compares any two paths, as --no-index does.
        rc, out, execvp = self.run_main(["diff", "a", "b"], work_tree=False)
        self.assertEqual(rc, 1)
        self.assertIn("outside a work tree", out)
        execvp.assert_not_called()
        rc, _, execvp = self.run_main(["blame", "--", "a"], work_tree=False)  # blame needs a repository anyway
        execvp.assert_called_once()


class TestWithGit(unittest.TestCase):
    """git-ro as the agent runs it: a command line, in a clone, next to a file it must not read."""

    SECRET = "SECRET_LINE_0123"

    def setUp(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        self.dir = base / "clone"
        self.dir.mkdir()
        self.secret = base / "secret.txt"
        self.secret.write_text(self.SECRET + "\n")
        self.run_git("init", "-q")
        (self.dir / "f.txt").write_text("a\nb\n")
        self.run_git("add", "f.txt")
        self.run_git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c0")

    def run_git(self, *args):
        return subprocess.run(["git", *args], cwd=self.dir, capture_output=True, text=True, check=True)

    def git_ro(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(ROOT / "scripts" / "git_ro.py"), *args], cwd=cwd or self.dir,
                              capture_output=True, text=True, timeout=60)

    def test_what_follows_a_swallowed_dashdash_never_reaches_git(self):
        out = self.dir.parent / f"{self.dir.name}-written"
        r = self.git_ro("log", "--decorate-refs", "--", f"--output={out}", "--format=tformat:x", "-1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("git-ro: refused: --output", r.stdout)
        self.assertFalse(out.exists())

    def test_no_bypass_reads_the_file_outside(self):
        secret, rel = str(self.secret), os.path.join("..", self.secret.name)
        for args in (("blame", "-S", secret, "f.txt"), ("blame", "-wS" + rel, "f.txt"),
                     ("blame", "--ignore-revs-file", secret, "f.txt"), ("blame", "--ignore-revs=" + rel, "f.txt"),
                     ("blame", "--conte=" + rel, "f.txt"), ("blame", "--cont", secret, "f.txt"),
                     ("log", "-pO" + secret), ("show", "-O", secret, "HEAD"),
                     ("log", "--decorate-refs", "--", "-pO" + secret),
                     ("diff", secret, "f.txt"), ("diff", rel, "f.txt"), ("diff", "f.txt", rel),
                     ("diff", "--", secret), ("diff", "--no-index", rel, "f.txt"),
                     ("log", "--show-signature", "-1"), ("log", "--format=%+G?", "-1"),
                     ("log", "--remerge-diff", "-1")):
            r = self.git_ro(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("git-ro: refused", r.stdout, args)
            self.assertNotIn(self.SECRET, r.stdout + r.stderr, args)

    def test_diff_outside_a_work_tree_is_refused(self):
        r = self.git_ro("diff", self.secret.name, "clone/f.txt", cwd=self.dir.parent)
        self.assertEqual(r.returncode, 1)
        self.assertIn("outside a work tree", r.stdout)
        self.assertNotIn(self.SECRET, r.stdout + r.stderr)

    @unittest.skipUnless(os.name == "posix", "os.execvp replaces the process on POSIX only")
    def test_an_allowed_command_runs_git(self):
        r = self.git_ro("log", "--format=%s", "-1")
        self.assertEqual((r.returncode, r.stdout), (0, "c0\n"))
        (self.dir / "f.txt").write_text("a\nc\n")
        self.run_git("add", "f.txt")
        r = self.git_ro("diff", "--cached", "--stat")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("f.txt", r.stdout)
        r = self.git_ro("blame", "-L", "1,1", "HEAD", "--", "f.txt")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(") a", r.stdout)


if __name__ == "__main__":
    unittest.main()
