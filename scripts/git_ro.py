#!/usr/bin/env python3
"""git-ro: ``git log``, ``git show`` and ``git merge-base``, for an agent whose tools are an
allowlist, with no option that reads or writes a file outside the clone or runs a program.

    git-ro log|show|merge-base [<option>...] [<revision>...] [-- <path>...]

The InferenceX Daily Analysis agent runs git only through this (its allowlist has no ``git``):
a prefix rule such as ``Bash(git log:*)`` cannot see inside an option cluster, and git's
``-O<orderfile>`` reads any file, alone or bundled (``-pO/dev/zero``). So every argument is
checked, those after a ``--`` too, as git can take a ``--`` as an option's value
(``--decorate-refs --``, ``-L --``) and read what follows as options. Refused:

- a short-option argument with an ``O`` in it (``-O``, ``-pO/x``);
- a long option that is, or abbreviates, one that writes a file (``--output``), reads one
  outside the clone (``--contents``, ``--no-index``, ``--orderfile``), points git or a program
  elsewhere (``--git-dir``, ``--work-tree``, ``--exec-path``, ``--ext-diff``, ``--textconv``,
  ``--namespace``) or writes objects into the clone (``--remerge-diff``, and ``--diff-merges``
  but for the formats that only read);
- what makes git run gpg, gpgsm or ssh-keygen on a commit's signature (``--show-signature``, a
  ``%G`` format, with or without a ``+``, ``-`` or space after the ``%``), which a PR branch
  fetched into the runner's clone could have written.

A path such as ``HEAD:../x`` or ``-L1,2:../x``, and an abbreviated option, git itself refuses.
"""

import os
import re
import sys

COMMANDS = ("log", "show", "merge-base")
REFUSED = ("--output", "--contents", "--no-index", "--orderfile", "--git-dir", "--work-tree", "--exec-path",
           "--ext-diff", "--textconv", "--namespace", "--show-signature", "--remerge-diff")
# --diff-merges formats that only read (remerge, r: re-merges into temporary objects in the clone).
DIFF_MERGES_READ = ("off", "none", "on", "first-parent", "1", "separate", "m", "combined", "c",
                    "dense-combined", "cc")
_SIGNATURE_FORMAT = re.compile(r"%[-+ ]?G")


def refusal(args: list[str]) -> str | None:
    """Why *args* (after the subcommand) are refused, or None."""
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
    return None


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        print(f"git-ro: runs only {', '.join(COMMANDS)}: git-ro log|show|merge-base [args]")
        return 1
    why = refusal(argv[1:])
    if why:
        print(f"git-ro: refused: {why}")
        return 1
    os.execvp("git", ["git", "--no-pager", *argv])
    return 1  # not reached


if __name__ == "__main__":
    sys.exit(main())
