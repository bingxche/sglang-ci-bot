#!/usr/bin/env python3
"""git-ro: ``git log``, ``show``, ``merge-base``, ``diff`` and ``blame``, for an agent whose tools
are an allowlist, with no option or path that reads or writes a file outside the clone or runs a
program.

    git-ro log|show|merge-base|diff|blame [<option>...] [<revision>...] [-- <path>...]

The agents that read text anyone can write (InferenceX Daily Analysis; CI Autofix Review and
Shadow Review, which read CI logs) run git only through this (their allowlists have no ``git``):
a prefix rule such as ``Bash(git log:*)`` cannot see inside an option cluster, and git's
``-O<orderfile>`` reads any file, alone or bundled (``-pO/dev/zero``). So every argument is
checked, those after a ``--`` too, as git can take a ``--`` as an option's value
(``--decorate-refs --``, ``-L --``) and read what follows as options. Refused:

- a short-option argument with an ``O`` in it (``-O``, ``-pO/x``), and for ``blame`` one with an
  ``S`` (``-S <revs-file>``, ``-wS/x``);
- a long option that is, or abbreviates, one that writes a file (``--output``), reads one
  outside the clone (``--contents``, ``--no-index``, ``--orderfile``, ``--ignore-revs-file``),
  points git or a program elsewhere (``--git-dir``, ``--work-tree``, ``--exec-path``,
  ``--ext-diff``, ``--textconv``, ``--namespace``) or writes objects into the clone
  (``--remerge-diff``, and ``--diff-merges`` but for the formats that only read); ``blame``
  takes abbreviations of its own options (``--conte=``, ``--ignore-revs=``);
- what makes git run gpg, gpgsm or ssh-keygen on a commit's signature (``--show-signature``, a
  ``%G`` format, with or without a ``+``, ``-`` or space after the ``%``), which a PR branch
  fetched into the runner's clone could have written;
- for ``diff`` and ``blame``, an argument that names a path outside the current directory, as
  written or with its symlinks resolved: ``git diff <path outside> <path>`` compares the two
  files as ``--no-index`` would (``git diff /proc/self/environ README.md``), and ``blame`` reads
  a tracked path from the work tree through a symlinked directory. These are the arguments that
  do not start with a dash, and every one after a ``--``; give a ``-S``/``-G`` string that
  starts with a ``/`` attached (``-S/x``). ``diff`` also runs only in a work tree: outside one,
  git compares any two paths.

A path such as ``HEAD:../x`` or ``-L1,2:../x``, and an abbreviated option of ``log``, ``show``
or ``diff``, git itself refuses.
"""

import os
import re
import subprocess
import sys

COMMANDS = ("log", "show", "merge-base", "diff", "blame")
REFUSED = ("--output", "--contents", "--no-index", "--orderfile", "--ignore-revs-file", "--git-dir", "--work-tree",
           "--exec-path", "--ext-diff", "--textconv", "--namespace", "--show-signature", "--remerge-diff")
# The commands that read a path from the file system (diff's implicit --no-index, blame's work-tree file).
PATH_COMMANDS = ("diff", "blame")
# --diff-merges formats that only read (remerge, r: re-merges into temporary objects in the clone).
DIFF_MERGES_READ = ("off", "none", "on", "first-parent", "1", "separate", "m", "combined", "c",
                    "dense-combined", "cc")
_SIGNATURE_FORMAT = re.compile(r"%[-+ ]?G")


def refusal(args: list[str], command: str = "log") -> str | None:
    """Why *args* (after the subcommand *command*) are refused for their options, or None."""
    for arg in args:
        if _SIGNATURE_FORMAT.search(arg):
            return f"{arg[:40]} (%G checks the commit's signature with gpg; use %H, %an, %s, ...)"
        if arg.startswith("--") and arg != "--":
            name, eq, value = arg.partition("=")
            for bad in REFUSED:
                if name.startswith(bad) or (len(name) >= 5 and bad.startswith(name)):
                    return f"{name} ({bad} reads or writes outside the clone, or runs a program)"
            if name == "--diff-merges" and not (eq and value.lower() in DIFF_MERGES_READ):
                return f"{arg[:40]} (give it as --diff-merges=<format>, not remerge)"
        elif arg.startswith("-") and "O" in arg:
            return (f"{arg[:40]} (-O reads a file outside the clone; for a string with an O and a dash, leave the "
                    "dash out (-S O3) or match it with -G '[-]O3')")
        elif command == "blame" and arg.startswith("-") and "S" in arg:
            return (f"{arg[:40]} (blame's -S reads a file outside the clone; give -L its range as the next "
                    "argument: -L 120,140 or -L :name)")
    return None


def _inside(path: str, root: str) -> bool:
    path, root = os.path.normcase(path), os.path.normcase(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def outside(arg: str, root: str) -> bool:
    """Whether *arg*, as a path from *root*, is outside it, as written or with symlinks resolved."""
    path = os.path.join(root, arg)
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return True
    return not (_inside(os.path.normpath(path), root) and _inside(real, root))


def path_refusal(args: list[str], root: str) -> str | None:
    """Why *args* of ``diff`` or ``blame`` name a path outside *root* (the current directory), or None:
    an argument that does not start with a dash, and every one after a ``--``."""
    dashdash = False
    for arg in args:
        if arg == "--" and not dashdash:
            dashdash = True
            continue
        if (dashdash or not arg.startswith("-")) and outside(arg, root):
            return (f"{arg[:60]} (a path outside the clone, as written or through a symlink; give a -S or -G "
                    "string that starts with a / attached: -S/x)")
    return None


def in_work_tree() -> bool:
    r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "true"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        print(f"git-ro: runs only {', '.join(COMMANDS)}: git-ro {'|'.join(COMMANDS)} [args]")
        return 1
    command, args = argv[0], argv[1:]
    why = refusal(args, command)
    if not why and command in PATH_COMMANDS:
        why = path_refusal(args, os.path.realpath(os.getcwd()))
        if not why and command == "diff" and not in_work_tree():
            why = "diff outside a work tree (git would compare any two paths)"
    if why:
        print(f"git-ro: refused: {why}")
        return 1
    os.execvp("git", ["git", "--no-pager", *argv])
    return 1  # not reached


if __name__ == "__main__":
    sys.exit(main())
