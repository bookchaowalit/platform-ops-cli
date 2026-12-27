#!/usr/bin/env python3
"""PreToolUse guard for headless Claude Code runs started by the Book Dev dispatcher.

Target repositories carry no Claude Code settings, so the dispatcher passes this
hook with ``--settings``. It reads the hook payload on stdin and denies:

  all policies
    - secret paths (``.env``, keys, ``~/.ssh``, ``~/.config``, CLI login caches
      such as ``~/.codex/auth.json`` and ``~/.claude/.credentials.json``, ...)
      and credential-named environment variables, in any tool
    - writes outside the run's working directory (edit tools, shell
      redirections, ``tee``/``cp``/``mv``/``dd``), and links that point
      outside it; /dev is fine. With ``--root`` the working directory is
      pinned at launch and the payload ``cwd`` (which follows every ``cd``) is
      only where relative paths start; a ``cwd`` outside the root is denied
    - sudo, ``git reset --hard``, ``git clean``, force pushes, recursive ``rm``
      outside the working directory, environment dumps
  ``branch`` (build-review worktree)
    - every push, branch switch, merge, tag or worktree change
    - GitHub, deploy, cloud, secret-manager and publish CLIs
    - outbound HTTP writes (curl/wget with a body or non-GET method)
    - writes to agent instruction files (AGENTS.md, CLAUDE.md, .claude/, ...)

Shell commands are tokenized with quoting respected, split on control
operators, and nested ``sh -c``/``eval``/``$(...)`` text is checked too. It is
defense in depth on top of the prompt rules and the dispatcher's own checks,
not a sandbox: a program written to evade string matching still can. Any
payload it cannot parse is denied.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

POLICIES = ("release", "branch")

_LEAD = r"(^|[/\s'\"=<>(:,])"
_TAIL = r"($|[\s'\"/;|&)<>,:])"
SECRET_PATH_RE = re.compile(
    _LEAD + r"("
    r"\.env(\.(?!example\b|sample\b|template\b|dist\b)[\w.-]+)?"
    r"|[\w.-]*\.(pem|key|p12|pfx|keystore|jks)"
    r"|id_(rsa|dsa|ecdsa|ed25519)[\w.-]*"
    r"|/proc/[^/\s]+/(environ|cmdline|mem)"
    r"|\.netrc|\.git-credentials|\.npmrc|\.pypirc|\.?credentials\.json|book-dev-dispatch\.env"
    r")" + _TAIL
    + r"|" + _LEAD + r"(~|\$HOME|\$\{HOME\}|/home/[^/\s]+|/root)/("
    r"\.(ssh|config|aws|gnupg|docker|kube|infisical|codex|railway|fly|wrangler|vercel|gemini|azure|terraform\.d)(/|$|[\s'\"<>])"
    # CLI login caches outside the directories above (Claude Code, Vercel).
    r"|(\.claude/\.credentials\.json|\.claude\.json|\.local/share/com\.vercel\.cli)" + _TAIL + r")",
    re.IGNORECASE,
)
SECRET_ENV_RE = re.compile(
    r"\$\{?[A-Z0-9_]*(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY|_PAT)\b",
)
AGENT_INSTRUCTION_RE = re.compile(
    r"(^|/)((AGENTS|CLAUDE|GEMINI)[^/]*\.md$|\.(agents|codex|claude|gemini|cursor)/|\.github/(agents|copilot-instructions))",
    re.IGNORECASE,
)
PATH_KEYS = ("file_path", "path", "notebook_path")
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
# Wrappers that run another program, with the options that take a separate value.
WRAPPERS: dict[str, set[str]] = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "command": set(), "builtin": set(), "exec": {"-a"}, "nohup": set(), "time": {"-f", "-o"},
    "nice": {"-n", "--adjustment"}, "ionice": {"-c", "-n", "-p"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "stdbuf": {"-i", "-o", "-e"},
    "xargs": {"-I", "-i", "-n", "-P", "-L", "-l", "-d", "-E", "-e", "-s", "-a", "--arg-file", "--delimiter", "--max-args"},
    "npx": {"-p", "--package"}, "bunx": {"-p", "--package"}, "uvx": {"--from", "--with", "-p", "--python"},
    "pipx": set(), "watch": {"-n", "--interval"}, "flock": {"-w", "--timeout"}, "setsid": set(),
}
SHELL_KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}", "[[", "]]"}
SKIP_SEGMENT = {"for", "case", "select", "esac", "in", "function"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "pwsh", "powershell"}
ESCALATE = {"sudo", "su", "doas", "pkexec", "runuser"}
# Release actions the build-review builder must leave to the dispatcher and owner.
BRANCH_DENY_CLI = {
    "gh", "hub", "glab", "vercel", "railway", "wrangler", "flyctl", "fly", "netlify", "heroku",
    "render", "kubectl", "helm", "terraform", "tofu", "pulumi", "aws", "gcloud", "gsutil", "az",
    "doppler", "infisical", "vault", "op", "twine", "ssh", "scp", "rsync", "sftp",
}
PUBLISH = {"npm", "pnpm", "yarn", "bun", "cargo", "gem", "poetry", "uv", "docker", "podman"}
PUBLISH_VERBS = {"publish", "push", "login", "deprecate", "unpublish", "owner", "dist-tag", "yank"}
# Git subcommands the builder may run in a worktree branch; anything else (aliases,
# push, merge, switch, remote, config writes ...) is denied.
GIT_BRANCH_ALLOW = {
    "add", "am", "apply", "blame", "branch", "cat-file", "check-attr", "check-ignore", "checkout",
    "cherry", "cherry-pick", "commit", "describe", "diff", "diff-files", "diff-index", "diff-tree",
    "fetch", "format-patch", "grep", "help", "log", "ls-files", "ls-remote", "ls-tree", "merge-base",
    "mv", "name-rev", "notes", "range-diff", "rebase", "reflog", "reset", "restore", "rev-list", "rev-parse",
    "revert", "rm", "shortlog", "show", "show-ref", "stash", "status", "symbolic-ref", "var",
    "version", "whatchanged",
}
# Options of allowed subcommands that run an arbitrary program.
GIT_EXEC_OPTS = {"--exec", "--upload-pack", "--receive-pack", "--ext-diff", "--textconv", "--open-files-in-pager"}
# Short forms per subcommand: rebase -x, fetch/ls-remote -u, grep -O (also inside clusters such as -ux).
GIT_EXEC_SHORT = {"rebase": "x", "fetch": "u", "ls-remote": "u", "grep": "O"}
# Environment overrides that change which config, hooks, ssh or editor git runs.
GIT_ENV_RE = re.compile(
    r"^(GIT_CONFIG\w*|GIT_SSH\w*|GIT_EXEC_PATH|GIT_DIR|GIT_WORK_TREE|GIT_COMMON_DIR|GIT_ASKPASS|SSH_ASKPASS"
    r"|GIT_PROXY_COMMAND|GIT_EXTERNAL_DIFF|GIT_EDITOR|GIT_SEQUENCE_EDITOR|GIT_TEMPLATE_DIR|GIT_INDEX_FILE)="
    r"|^(EDITOR|VISUAL|PAGER|GIT_PAGER|LESSOPEN|LESSCLOSE)=(?!(cat|true|:|less|more)?$)"
)
GIT_BRANCH_DENY = {"push", "switch", "merge", "tag", "worktree", "remote", "filter-branch", "filter-repo", "update-ref"}
GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--attr-source", "--config-env",
                  "--super-prefix"}
# Global flags the builder may pass before the subcommand; any other global option is denied.
GIT_GLOBAL_FLAGS = {"-p", "--paginate", "-P", "--no-pager", "--no-replace-objects", "--literal-pathspecs",
                    "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs", "--no-optional-locks",
                    "--no-advice", "--version", "--help", "-C"}
CURL_VALUE_SHORT = set("oHuAewmxbcKErYyzCPQUDJ")
CONTROL_OPS = {";", "&&", "||", "|", "&", "(", ")", "|&", ";;", "\n"}
BACKTICK_RE = re.compile(r"`([^`]*)`")


def _deny(reason: str) -> str:
    return f"Book Dev dispatch guard: {reason}"


class _Ctx:
    """Where a shell command runs: the permitted root and the directory after any `cd`.

    A `cd` inside `( ... )`, `$( ... )`, backticks or `bash -c` does not move the outer
    shell, so those scopes save and restore ``here``."""

    def __init__(self, root: Path, policy: str, here: Path | None = None) -> None:
        self.root = root
        self.here = here or root
        self.policy = policy


def _resolve(path: str, base: Path) -> Path | None:
    if "$" in path:
        return None  # a variable could point anywhere
    target = Path(os.path.expanduser(path))
    if not target.is_absolute():
        target = base / target
    try:
        return target.resolve()
    except OSError:
        return None


def _within(resolved: Path | None, root: Path) -> bool:
    return resolved is not None and (resolved == root or root in resolved.parents)


# Secret directories and CLI login caches (gh lives under ~/.config) in the home directory.
HOME_SECRET_DIRS = tuple(Path.home() / name for name in (
    ".ssh", ".config", ".aws", ".gnupg", ".docker", ".kube", ".infisical", ".codex", ".railway", ".fly",
    ".wrangler", ".vercel", ".gemini", ".azure", ".terraform.d", ".local/share/com.vercel.cli"))
HOME_SECRET_FILES = tuple(Path.home() / name for name in (".claude/.credentials.json", ".claude.json"))


def _secret_resolved(path: str, base: Path) -> bool:
    """A relative path such as ../../.ssh/id_rsa still lands in a secret directory."""
    resolved = _resolve(path, base)
    return resolved is not None and (
        any(resolved == secret or secret in resolved.parents for secret in HOME_SECRET_DIRS)
        or resolved in HOME_SECRET_FILES
        or bool(SECRET_PATH_RE.search(" " + resolved.as_posix() + " "))
    )


def _contains_secret(path: str, base: Path) -> bool:
    """Whether a search root such as ~ or ~/.claude would walk into a secret location."""
    resolved = _resolve(path, base)
    return resolved is None or any(resolved in secret.parents for secret in HOME_SECRET_DIRS + HOME_SECRET_FILES)


def _write_reason(path: str, ctx: _Ctx) -> str | None:
    resolved = _resolve(path, ctx.here)
    if resolved is None:
        return "write target could not be resolved"
    if Path("/dev") in resolved.parents:
        return None
    if not _within(resolved, ctx.root):
        return "writes are limited to the working directory"
    if ".git" in resolved.relative_to(ctx.root).parts:
        return "git metadata (config, hooks) is not writable"
    if ctx.policy == "branch" and AGENT_INSTRUCTION_RE.search(resolved.relative_to(ctx.root).as_posix()):
        return "agent instruction files go to the owner, not the builder"
    return None


def _writes_reason(paths: list[str], ctx: _Ctx) -> str | None:
    for path in paths:
        reason = _write_reason(path, ctx)
        if reason:
            return reason
    return None


def _tokens(command: str) -> list[str]:
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _segments(tokens: list[str]) -> list[list[str]]:
    """Simple commands, with "(" / ")" marker entries where a subshell opens and closes."""
    segments: list[list[str]] = [[]]
    for token in tokens:
        # shlex groups adjacent punctuation (`);`, `&&(`), so any run of control characters splits.
        if token in CONTROL_OPS or (token and set(token) <= set(";&|()")):
            for char in token:
                if char in "()":
                    segments += [[char], []]
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _env_option_reason(rest: list[str]) -> str | None:
    """env may only set or unset variables; --chdir, --split-string and the rest are denied."""
    while rest:
        opt = rest[0]
        if opt in {"-u", "--unset"}:
            rest = rest[2:]
        elif opt in {"-i", "--ignore-environment", "-"} or opt.startswith("--unset=") or re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*=.*", opt
        ):
            rest = rest[1:]
        elif opt.startswith("-"):
            return f"env {opt} is not allowed; only VAR=value, -i and -u are"
        else:
            break
    return None


def _strip_prefix(argv: list[str], problems: list[str] | None = None) -> list[str]:
    """Drop keywords, env assignments and wrappers so argv[0] is the real program.

    ``problems`` collects option misuse of an ``env`` that is actually run (not an
    argument such as ``rg env``)."""
    while argv:
        head = argv[0]
        name = os.path.basename(head)
        if head in SHELL_KEYWORDS or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", head):
            argv = argv[1:]
        elif name in WRAPPERS and len(argv) > 1:
            if name == "env" and problems is not None and (reason := _env_option_reason(argv[1:])):
                problems.append(reason)
            takes_value = WRAPPERS[name]
            rest = argv[1:]
            while rest:
                if rest[0] == "--":
                    rest = rest[1:]
                    break
                if rest[0] in takes_value:
                    rest = rest[2:]
                elif rest[0].startswith("-") or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", rest[0]):
                    rest = rest[1:]
                elif name == "timeout" and re.fullmatch(r"[\d.]+[smhd]?", rest[0]):
                    rest = rest[1:]
                    break
                else:
                    break
            if not rest:
                return [name]  # bare `env FOO=1` still prints the environment
            argv = rest
        else:
            break
    return argv


def _git_reason(args: list[str], policy: str) -> str | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if policy == "branch" and (args[i] == "-c" or args[i].startswith(("-c", "--config-env"))):
            return "git -c overrides (hooks, aliases, remotes, credentials) are not allowed"
        name = args[i].split("=", 1)[0]
        if policy == "branch" and name in {"--git-dir", "--work-tree", "--exec-path", "--namespace", "--attr-source",
                                           "--super-prefix"}:
            return "git must run on this worktree's own repository"
        if policy == "branch" and name not in GIT_GLOBAL_FLAGS and not args[i].startswith("-C"):
            return f"git global option {name} is not on the builder's list"
        i += 2 if args[i] in GIT_VALUE_OPTS else 1
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1:]
    short = "".join(item[1:] for item in rest if re.fullmatch(r"-[A-Za-z]+", item))
    longs = {item.split("=", 1)[0] for item in rest if item.startswith("--")}
    if sub == "reset" and "--hard" in longs:
        return "git reset --hard discards work"
    if sub == "clean":
        return "git clean deletes untracked work"
    if sub == "push" and (
        "f" in short or "d" in short
        or longs & {"--force", "--force-with-lease", "--force-if-includes", "--mirror", "--delete", "--prune"}
        or any(item.startswith(("+", ":")) for item in rest)
    ):
        return "force or deleting pushes are never allowed"
    if sub == "branch" and ({"D", "d", "m", "M", "f"} & set(short) or longs & {"--delete", "--move", "--force"}):
        return "deleting, renaming or forcing branches is not allowed"
    if policy == "branch":
        if sub == "symbolic-ref" and (
            [item for item in rest if not item.startswith("-")][1:] or {"-d", "--delete", "-m"} & set(rest)
        ):
            return "git symbolic-ref may only read HEAD; repointing it is the dispatcher's step"
        if sub not in GIT_BRANCH_ALLOW or sub in GIT_BRANCH_DENY:
            return f"git {sub} is not on the builder's list; commit on this branch only"
        long_opts = {item.split("=", 1)[0] for item in rest if item.startswith("--") and len(item) > 2}
        # Git accepts unambiguous prefixes (`--exe`), so a prefix of an exec option counts too.
        prefixed = any(len(opt) >= 4 and any(full.startswith(opt) for full in GIT_EXEC_OPTS) for opt in long_opts)
        short_exec = GIT_EXEC_SHORT.get(sub)
        clustered = short_exec is not None and any(
            item.startswith("-") and not item.startswith("--") and short_exec in item[1:] for item in rest
        )
        if prefixed or clustered:
            return f"git {sub} options that run another program are not allowed"
        output = next((item.split("=", 1)[1] for item in rest if item.startswith("--output=")), None)
        if output is None and "--output" in rest and rest.index("--output") + 1 < len(rest):
            output = rest[rest.index("--output") + 1]
        if output is not None:
            return "git --output is not allowed; redirect inside the working directory instead"
        if sub in GIT_BRANCH_DENY:
            return f"git {sub} is the dispatcher's or owner's step; commit on this branch only"
        if sub == "checkout" and "--" not in rest:
            return "do not switch branches; use `git checkout -- <path>` or `git restore` for files"
        if sub == "fetch":
            return _fetch_reason(rest)
    return None


# git fetch options that take a separate value, so it is not read as the remote or a refspec.
FETCH_VALUE_OPTS = {"--depth", "--deepen", "--shallow-since", "--shallow-exclude", "--negotiation-tip", "-o",
                    "--server-option", "-j", "--jobs", "--filter", "--upload-pack", "--refmap"}


def _fetch_reason(rest: list[str]) -> str | None:
    """Worktrees share branch refs, so a fetch may only write remote-tracking refs.

    `git fetch origin +HEAD:refs/heads/main` would move the owner's checked-out
    branch from the builder's worktree; refspec destinations must sit under
    refs/remotes/, and --update-head-ok and --refmap are denied."""
    if _long_opt(rest, "--update-head-ok", 4) or _long_opt(rest, "--refmap", 5):
        return "git fetch --update-head-ok/--refmap can rewrite shared branches"
    if _long_opt(rest, "--stdin", 4):
        return "git fetch --stdin refspecs cannot be checked; pass them as arguments"
    positional, _ = _parse(rest, FETCH_VALUE_OPTS)
    multiple = _long_opt(rest, "--multiple", 4) or _long_opt(rest, "--all", 4)
    for refspec in [] if multiple else positional[1:]:
        source, colon, dest = refspec.lstrip("+").partition(":")
        if colon and dest and not dest.startswith("refs/remotes/"):
            return "git fetch may only update refs/remotes/; local branches are shared with the owner's checkout"
    return None


def _parse(args: list[str], value_opts: set[str]) -> tuple[list[str], dict[str, list[str]]]:
    """Split args into positionals and option values (`-o x`, `-ox`, `-sSLo x`, `--opt=x`, `--opt x`)."""
    positional: list[str] = []
    values: dict[str, list[str]] = {}
    i = 0
    while i < len(args):
        item = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if item == "--":
            positional += args[i + 1:]
            break
        if item.startswith("--"):
            name, eq, value = item.partition("=")
            if name in value_opts:
                if eq:
                    values.setdefault(name, []).append(value)
                elif nxt is not None:
                    values.setdefault(name, []).append(nxt)
                    i += 1
        elif item.startswith("-") and len(item) > 1:
            for j, char in enumerate(item[1:], start=1):
                if f"-{char}" in value_opts:
                    rest = item[j + 1:]
                    if rest:
                        values.setdefault(f"-{char}", []).append(rest)
                    elif nxt is not None:
                        values.setdefault(f"-{char}", []).append(nxt)
                        i += 1
                    break
        else:
            positional.append(item)
        i += 1
    return positional, values


# Package-manager global options whose value is not the subcommand.
PM_VALUE_OPTS = {"--filter", "-F", "--prefix", "-C", "--dir", "--workspace", "--cwd", "--registry",
                 "--userconfig", "--loglevel", "--cache", "--config", "-c", "--context", "-H", "--host"}


def _http_write(program: str, args: list[str]) -> bool:
    long_writes = {"--data", "--data-raw", "--data-binary", "--data-urlencode", "--form", "--form-string",
                   "--upload-file", "--json", "--post-data", "--post-file", "--body-data", "--body-file"}
    methods: list[str] = []
    if program in {"http", "https", "xh"}:
        # HTTPie: `http [METHOD] URL [field=value | field:=json | field@file ...]`
        positional = [item for item in args if not item.startswith("-")]
        if {"POST", "PUT", "PATCH", "DELETE"} & set(positional):
            return True
        if any(re.match(r"[^=:@\s]+(:=@?|=@?|@)(?!=)", item) and "==" not in item for item in positional[1:]):
            return True
    for i, item in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if item.startswith("--"):
            name, _, value = item.partition("=")
            if name in long_writes:
                return True
            if name in {"--request", "--method"}:
                methods.append(value or nxt)
        elif item.startswith("-") and len(item) > 1 and program in {"curl", "xh", "http", "https"}:
            flags = item[1:]
            for j, char in enumerate(flags):
                if char in "dFT":
                    return True
                if char == "X":
                    methods.append(flags[j + 1:] or nxt)
                    break
                if char in CURL_VALUE_SHORT:
                    break
    return any(method.upper() not in {"GET", "HEAD", "OPTIONS"} for method in methods)


def _link_reason(paths: list[str], target_dirs: list[str], ctx: _Ctx, from_link_dir: bool,
                 no_target: bool = False, no_dereference: bool = False) -> str | None:
    """Where a new link points must pass the same write check as the link itself.

    Writes later in the command go through the link (`ln -s ../other out && printf x >
    out/f`) but are checked before it exists, so a link may only point inside the
    working directory. A plain symbolic referent is relative to the link's directory:
    the destination when it is an existing directory, else its parent. -T always
    makes the destination the link; -n only does when it is a symlink to a directory. A destination made later in the same command is
    checked from its parent, which is never laxer. Hard links, `ln -r` and `cp -s/-l`
    sources are relative to the current directory."""
    if target_dirs:
        sources, link_dirs = paths, list(target_dirs)
    elif len(paths) > 1:
        sources, dest = paths[:-1], paths[-1]
        resolved = _resolve(dest, ctx.here)
        if resolved is None:
            return "link location could not be resolved"
        into_dir = resolved.is_dir() and not no_target and not (
            no_dereference and Path(ctx.here, os.path.expanduser(dest)).is_symlink())
        link_dirs = [dest if into_dir else str(Path(dest).parent)]
    else:
        sources, link_dirs = paths, []
    for link_dir in (link_dirs or ["."]) if from_link_dir else ["."]:
        base = _resolve(link_dir, ctx.here)
        if base is None:
            return "link location could not be resolved"
        scoped = _Ctx(ctx.root, ctx.policy)
        scoped.here = base
        for source in sources:
            reason = _write_reason(source, scoped)
            if reason:
                return f"links may only point inside the working directory ({reason})"
    return None


def _carries_escaping_link(source: str, ctx: _Ctx) -> bool:
    """Whether copying or moving ``source`` as-is would carry a symlink that may point out.

    A symlink keeps its target text, so `a/link -> ../b` moved one level up points
    outside. Only relative targets without `..` that pass the write check from the
    root are safe anywhere inside the tree. Fails closed past GLOB_WALK_LIMIT."""
    resolved = _resolve(source, ctx.here)
    if resolved is None:
        return True
    start = Path(ctx.here, os.path.expanduser(source))

    def escapes(link: Path) -> bool:
        try:
            target = os.readlink(link)
        except OSError:
            return True
        return target.startswith(("/", "~")) or ".." in Path(target).parts or bool(_write_reason(target, _Ctx(ctx.root, ctx.policy)))

    if start.is_symlink():
        return escapes(start)
    if not start.is_dir():
        return False
    seen = 0
    for directory, dirs, files in os.walk(start):
        seen += 1 + len(dirs) + len(files)
        if seen > GLOB_WALK_LIMIT:
            return True
        if any(escapes(Path(directory, name)) for name in dirs + files if Path(directory, name).is_symlink()):
            return True
    return False


def _long_opt(args: list[str], name: str, minimum: int) -> bool:
    """Whether ``args`` holds ``name`` or an unambiguous abbreviation of it (getopt_long)."""
    return any(len(opt) >= minimum and name.startswith(opt)
               for opt in (item.split("=", 1)[0] for item in args if item.startswith("--")))


def _split_redirections(argv: list[str], ctx: _Ctx) -> tuple[list[str], str | None]:
    """The words of a segment without its redirections, or the reason a redirection target is not writable.

    `> f`, `>> f`, `&> f` are writes; `>&2`, `< f` and here-doc words are not."""
    words: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if set(token) <= set("<>&"):
            target = argv[i + 1] if i + 1 < len(argv) else ""
            if ">" in token and target and not re.fullmatch(r"\d+|-", target):
                reason = _write_reason(target, ctx)
                if reason:
                    return words, reason
            i += 2
            continue
        words.append(token)
        i += 1
    return words, None


def _precheck_reason(argv: list[str], ctx: _Ctx) -> str | None:
    """Checks that look at every word of the segment, before wrappers are stripped."""
    if ctx.policy == "branch" and any(GIT_ENV_RE.match(word) for word in argv):
        return "git environment overrides (config, ssh, hooks, editor) are not allowed"
    for word in argv:
        if ("/" in word or word.startswith((".", "~"))) and _secret_resolved(
            word.split("=", 1)[-1], ctx.here
        ):
            return "the command touches a secret or credential path"
    return None


def _cd_reason(positional: list[str], ctx: _Ctx) -> str | None:
    target = _resolve(positional[0], ctx.here) if positional else None
    if target is None or not _within(target, ctx.root):
        return "stay inside the working directory (cd)"
    ctx.here = target
    return None


def _shell_reason(args: list[str], ctx: _Ctx, depth: int) -> str | None:
    """`sh -c '...'`: the quoted command is checked in its own scope."""
    for j, item in enumerate(args):
        is_c = (re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", item) and not item.startswith("--")) or item.lower() in {
            "-command", "-encodedcommand", "-ec"}
        if is_c:
            if item.lower() in {"-encodedcommand", "-ec"}:
                return "encoded PowerShell commands cannot be checked"
            if j + 1 < len(args):
                saved = ctx.here
                reason = _command_reason(args[j + 1], ctx, depth + 1)
                ctx.here = saved
                return reason
    return None


def _git_command_reason(args: list[str], ctx: _Ctx) -> str | None:
    # Global `-C dir` / `-Cdir` options apply cumulatively, as git does (`-C sub -C ../..`).
    base: Path | None = ctx.here
    k = 0
    while k < len(args) and args[k].startswith("-"):
        item = args[k]
        target = args[k + 1] if item == "-C" and k + 1 < len(args) else item[2:] if item.startswith("-C") and len(item) > 2 else None
        if target is not None:
            base = _resolve(target, base) if base is not None else None
            if ctx.policy == "branch" and not _within(base, ctx.root):
                return "git -C must stay inside the working directory"
        k += 2 if item in GIT_VALUE_OPTS else 1
    return _git_reason(args, ctx.policy)


def _terminal_reason(program: str, args: list[str], positional: list[str], ctx: _Ctx, depth: int
                     ) -> tuple[bool, str | None]:
    """Programs that settle the whole segment: (True, reason or None), else (False, None) to go on."""
    if program in {"cd", "pushd"}:
        return True, _cd_reason(positional, ctx)
    if program in ESCALATE:
        return True, f"{program} is not allowed"
    if program in SHELLS:
        return True, _shell_reason(args, ctx, depth)
    if program == "eval" and args:
        return True, _command_reason(" ".join(args), ctx, depth + 1)
    names = [item for item in args if not item.startswith(("-", "+"))]
    if program == "printenv" or (program in {"env", "export", "declare", "typeset"} and not names) or (
        program == "set" and not args
    ):
        return True, "reading environment variables can expose credentials"
    if program == "git":
        return True, _git_command_reason(args, ctx)
    return False, None


# `npx`-style runners execute a binary; `npm run <script>` names a package script.
_RUNS_BINARY = {"npm": {"exec", "x"}, "pnpm": {"exec", "dlx"}, "yarn": {"exec", "dlx"}, "bun": {"x"}, "uv": {"run"}}


def _prewrite_reason(program: str, args: list[str], positional: list[str], ctx: _Ctx, depth: int) -> str | None:
    """Runners that start another program, package-manager release CLIs and recursive rm."""
    if program in _RUNS_BINARY and len(positional) > 1 and positional[0] in _RUNS_BINARY[program]:
        runner = args[args.index(positional[0]) + 1:]
        while runner and runner[0].startswith("-"):
            runner = runner[1:]
        reason = _segment_reason(runner, ctx, depth)
        if reason:
            return reason
    if program in {"yarn", "pnpm", "bun"} and positional[:1] and positional[0] in BRANCH_DENY_CLI and ctx.policy == "branch":
        return f"{program} {positional[0]} runs a release or cloud CLI"
    if program == "rm" and any(re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*|--recursive", item) for item in args):
        targets = [item for item in args if not item.startswith("-")]
        if not targets or any(
            item in {"*", ".", "./"} or not _within(_resolve(item, ctx.here), ctx.root) for item in targets
        ):
            return "recursive rm is limited to paths inside the working directory"
    return None


def _ln_reason(args: list[str], paths: list[str], target_dirs: list[str], shorts: set[str], ctx: _Ctx) -> str | None:
    symbolic = "s" in shorts or _long_opt(args, "--symbolic", 4)
    relative = "r" in shorts or _long_opt(args, "--relative", 3)
    no_target = "T" in shorts or _long_opt(args, "--no-target-directory", 6)
    no_dereference = "n" in shorts or _long_opt(args, "--no-dereference", 6)
    return _link_reason(paths, target_dirs, ctx, symbolic and not relative, no_target, no_dereference)


def _cp_reason(args: list[str], paths: list[str], target_dirs: list[str], shorts: set[str], ctx: _Ctx) -> str | None:
    reason = None
    if {"s", "l"} & shorts or _long_opt(args, "--symbolic-link", 4) or _long_opt(args, "--link", 3):
        reason = _link_reason(paths, target_dirs, ctx, False)
    # -a/-d/-P/-r and friends copy symlinks as symlinks unless -L dereferences them;
    # --preserve=links/all only keeps attributes and hard-link relationships.
    keeps_links = bool(set("adPRr") & shorts) or any(_long_opt(args, name, 4) for name in (
        "--archive", "--recursive", "--no-dereference"))
    if keeps_links and "L" not in shorts and not _long_opt(args, "--dereference", 4) and any(
        _carries_escaping_link(item, ctx) for item in (paths if target_dirs else paths[:-1])
    ):
        reason = "copied symlinks would point outside the working directory; copy with -L"
    return reason


def _copy_targets(program: str, args: list[str], ctx: _Ctx) -> tuple[list[str], str | None]:
    """cp, install and ln: where they write, and a reason when a link they make or carry points out."""
    paths, opts = _parse(args, {"-t", "--target-directory", "-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group"})
    target_dirs = opts.get("-t", []) + opts.get("--target-directory", [])
    targets = target_dirs or (paths[-1:] if len(paths) > 1 else [])
    shorts = set("".join(item[1:] for item in args if re.fullmatch(r"-[A-Za-z]+", item)))
    reason = None
    if program == "ln":
        reason = _ln_reason(args, paths, target_dirs, shorts, ctx)
    elif program == "cp":
        reason = _cp_reason(args, paths, target_dirs, shorts, ctx)
    return targets, reason


def _move_targets(args: list[str], ctx: _Ctx) -> tuple[list[str], str | None]:
    paths, opts = _parse(args, {"-t", "--target-directory", "-S", "--suffix"})
    targets = paths + opts.get("-t", []) + opts.get("--target-directory", [])  # the source disappears too
    # Only what is moved carries its links; the destination keeps its own.
    sources = paths if "-t" in opts or "--target-directory" in opts else paths[:-1]
    if any(_carries_escaping_link(item, ctx) for item in sources):
        return targets, "moved symlinks would point outside the working directory"
    return targets, None


def _download_targets(program: str, args: list[str]) -> list[str]:
    out_opts = ({"-o", "--output", "--output-dir", "-D", "--dump-header", "-c", "--cookie-jar",
                 "--trace", "--trace-ascii", "--stderr", "--libcurl", "--etag-save", "--hsts", "--alt-svc"} if program == "curl"
                else {"-O", "--output-document", "-P", "--directory-prefix", "-o", "--output-file", "-a", "--append-output"})
    value_opts = out_opts | ({"-H", "-d", "-u", "-A", "-e", "-X", "-F", "-T", "-m", "-w", "-x", "-b", "-c", "-K", "-E", "-r", "-C", "-Y", "-y", "-z", "-U", "-Q", "-P", "-D", "-J"}
                             if program == "curl" else set())
    _, opts = _parse(args, value_opts)
    return [value for name in out_opts for value in opts.get(name, [])]


def _write_targets(program: str, args: list[str], positional: list[str], ctx: _Ctx) -> tuple[list[str], str | None]:
    """The paths the program writes to, and a reason when something it does is not allowed."""
    if program in {"tee", "touch", "mkdir", "truncate", "rmdir", "unlink", "rm", "chmod", "chown", "shred"}:
        return (positional[1:] if program in {"chmod", "chown"} else positional), None
    if program in {"cp", "install", "ln"}:
        return _copy_targets(program, args, ctx)
    if program == "mv":
        return _move_targets(args, ctx)
    if program == "dd":
        return [item[3:] for item in args if item.startswith("of=")], None
    if program in {"sed", "perl"} and any(re.fullmatch(r"-[A-Za-z]*i.*|--in-place(=.*)?", item) for item in args):
        paths, opts = _parse(args, {"-e", "--expression", "-f", "--file", "-l", "--line-length"})
        scripted = any(name in opts for name in ("-e", "--expression", "-f", "--file"))
        return (paths if scripted else paths[1:]), None
    if program in {"curl", "wget"}:
        return _download_targets(program, args), None
    return [], None


def _branch_reason(program: str, args: list[str]) -> str | None:
    """What the build-review builder may not run, on top of the checks every policy has."""
    if program in BRANCH_DENY_CLI:
        return f"{program} performs release, cloud or remote actions reserved for the dispatcher and owner"
    # The subcommand after global options (`pnpm --filter app publish`), plus the next word
    # for `yarn npm publish` / `docker image push`; later words are arguments (`--grep publish`).
    words, _ = _parse(args[:args.index("--")] if "--" in args else args, PM_VALUE_OPTS)
    verbs = PUBLISH_VERBS & set(words[:2] if words[:1] in (["npm"], ["image"], ["buildx"]) else words[:1])
    if program in {"docker", "podman"} and "--push" in args:
        return f"{program} --push publishes an image"
    if program in PUBLISH and verbs:
        return f"{program} {sorted(verbs)[0]} is a release action"
    if program in {"curl", "wget", "http", "https", "xh"} and _http_write(program, args):
        return "outbound HTTP writes are not allowed from the builder"
    return None


def _segment_reason(argv: list[str], ctx: _Ctx, depth: int) -> str | None:
    words, reason = _split_redirections(argv, ctx)
    if reason:
        return reason
    reason = _precheck_reason(argv, ctx)
    if reason:
        return reason
    problems: list[str] = []
    argv = _strip_prefix(words, problems)
    if ctx.policy == "branch" and problems:
        return problems[0]
    if not argv or os.path.basename(argv[0]) in SKIP_SEGMENT:
        return None
    program = os.path.basename(argv[0]).lower()
    if program.endswith(".exe"):
        program = program[:-4]
    args = argv[1:]
    positional = [item for item in args if not item.startswith("-")]
    done, reason = _terminal_reason(program, args, positional, ctx, depth)
    if done:
        return reason
    reason = _prewrite_reason(program, args, positional, ctx, depth)
    if reason:
        return reason
    targets, reason = _write_targets(program, args, positional, ctx)
    if reason:
        return reason
    reason = _writes_reason(targets, ctx)
    if reason:
        return reason
    if ctx.policy == "branch":
        return _branch_reason(program, args)
    return None


def _outside_single_quotes(command: str) -> str:
    """The command with single-quoted text (and escaped characters) blanked, same length."""
    out: list[str] = []
    single = double = escaped = False
    for char in command:
        if escaped:
            out.append(" ")
            escaped = False
        elif char == "\\" and not single:
            out.append(" ")
            escaped = True
        elif char == "'" and not double:
            single = not single
            out.append(" ")
        elif single:
            out.append(" ")
        else:
            if char == '"':
                double = not double
            out.append(char)
    return "".join(out)


def _substitutions(text: str) -> list[str]:
    """Bodies of `$( ... )` with balanced parentheses, outermost first, plus backtick bodies."""
    bodies: list[str] = []
    start = text.find("$(")
    while start != -1:
        depth, i = 0, start + 1
        while i < len(text):
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        bodies.append(text[start + 2:i])
        start = text.find("$(", start + 2)
    return bodies + [match.group(1) for match in BACKTICK_RE.finditer(text)]


def _command_reason(command: str, ctx: _Ctx, depth: int = 0) -> str | None:
    if depth > 4:
        return "nested shells are too deep to check"
    if SECRET_PATH_RE.search(command):
        return "the command touches a secret or credential path"
    if SECRET_ENV_RE.search(command):
        return "the command reads a credential-named environment variable"
    # The shell keeps single-quoted text literal: `$(...)` and backticks there are not run.
    # Here-docs and $'...' quoting are not modelled: with a substitution present, deny.
    if ("<<" in command or "$'" in command) and ("$(" in command or "`" in command) and ctx.policy == "branch":
        return "here-docs or $'...' with command substitution cannot be checked; write the file with the Write tool"
    live = command if ("<<" in command or "$'" in command) else _outside_single_quotes(command)
    for body in _substitutions(live):
        saved = ctx.here
        reason = _command_reason(body, ctx, depth + 1)
        ctx.here = saved
        if reason:
            return reason
    # Unquoted backticks open and close a subshell scope, like `$( ... )`.
    chars: list[str] = []
    opening = True
    for i, char in enumerate(command):
        if char == "`" and live[i] == "`":
            chars.append(" ( " if opening else " ) ")
            opening = not opening
        else:
            chars.append(char)
    scopes: list[Path] = []
    for segment in _segments(_tokens("".join(chars))):
        if segment == ["("]:
            scopes.append(ctx.here)
            continue
        if segment == [")"]:
            ctx.here = scopes.pop() if scopes else ctx.here
            continue
        reason = _segment_reason(segment, ctx, depth)
        if reason:
            return reason
    return None


# ripgrep's file types for Grep's `type` filter (the common ones; others scan every file).
GREP_TYPE_GLOBS = {
    "py": "*.{py,pyi}", "js": "*.{js,mjs,cjs,jsx,vue}", "ts": "*.{ts,tsx,mts,cts}", "go": "*.go", "rust": "*.rs",
    "java": "*.{java,jsp,properties}", "md": "*.{md,markdown,mdown,mdx,mkd,mkdn,mdwn,ron}", "json": "*.{json,sarif}",
    "yaml": "*.{yaml,yml}", "sh": "*.{sh,bash,zsh,csh,ksh,tcsh}", "html": "*.{htm,html,ejs}", "css": "*.{css,scss}",
    "sql": "*.{sql,psql}", "toml": "*.toml", "rb": "*.{rb,gemspec}", "php": "*.{php,php3,php4,php5,phtml}",
    "c": "*.{c,h,H,cats}", "cpp": "*.{C,cc,cpp,cxx,h,H,hh,hpp,hxx,inl}",
}
GLOB_WALK_LIMIT = 50000  # files and directories together
GLOB_WALK_SECONDS = 5.0
GLOB_MAX_PATTERNS = 64
# Glob syntax the matcher below does not model the way ripgrep does: negated classes,
# escapes, whitespace, nested braces, `!` negation and directory-only trailing `/`.
GLOB_UNMODELLED_RE = re.compile(r"\[[!^]|\\|\s|\{[^}]*\{|^!|/$")


def _expand_braces(pattern: str, budget: list[int]) -> list[str]:
    match = re.search(r"\{([^{}]*)\}", pattern)
    if not match:
        return [pattern]
    head, tail = pattern[: match.start()], pattern[match.end():]
    out: list[str] = []
    for option in match.group(1).split(","):
        budget[0] -= 1
        if budget[0] < 0:
            raise ValueError("too many brace expansions")
        out += _expand_braces(head + option + tail, budget)
    return out


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate one brace-free glob to a regex over root-relative POSIX paths.

    A pattern without `/` matches at any depth; a leading `/` anchors it to the root.
    `*` and `?` stay within one path segment (dotfiles included), `**` spans segments."""
    if pattern.startswith("/"):
        pattern = pattern.lstrip("/")
    elif "/" not in pattern:
        pattern = "**/" + pattern
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                raise ValueError("unclosed character class")
            out.append("[" + pattern[i + 1:end].replace("\\", "\\\\") + "]")
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.DOTALL)


def _glob_selects_secret(selector: str, root: Path, cwd: Path | None = None, absolute: bool = True) -> bool:
    """Whether a Grep/Glob glob could select a secret file under ``root``.

    The glob is matched against the real files (hidden files included, symlinked
    directories followed, real cycles cut) rather than inspected as text, so `.e[n]v`
    or `{.e,x}nv` cannot dodge a name check. It fails closed: unmodelled syntax, too
    many brace expansions, an unreadable root, or a walk past GLOB_WALK_LIMIT entries
    or GLOB_WALK_SECONDS all deny."""
    if SECRET_PATH_RE.search(" " + selector + " ") or _secret_resolved(selector, root):
        return True
    # An absolute Glob pattern (`~/.claude/.cred*`) is walked from its literal prefix, not the
    # root. Grep globs (ripgrep) stay below the root, where a leading `/` only anchors them.
    if absolute and selector.startswith(("/", "~")) and not any(selector.startswith(str(base) + "/") for base in (root, cwd) if base):
        literal = re.split(r"[*?\[{]", selector, maxsplit=1)[0]
        prefix = (literal if literal == selector else literal.rpartition("/")[0]) or "/"
        if _contains_secret(prefix, root) or _secret_resolved(prefix, root):
            return True
    if GLOB_UNMODELLED_RE.search(selector) or ("," in selector and "{" not in selector):
        return True
    # A glob may be anchored at the search root or at the session cwd, depending on the
    # tool, so each file is matched relative to both; an absolute glob under either
    # base is reduced to the anchored form for that base.
    bases = list(dict.fromkeys(base for base in (root, cwd) if base is not None))
    selectors = {base: "/" + selector[len(str(base)) + 1:] if selector.startswith(str(base) + "/") else selector
                 for base in bases}
    deadline = time.monotonic() + GLOB_WALK_SECONDS
    try:
        patterns = {base: [_glob_regex(p) for p in _expand_braces(selectors[base], [GLOB_MAX_PATTERNS])]
                    for base in bases}
        if not root.is_dir():
            return True
        seen = 0
        for directory, dirs, files in os.walk(root, followlinks=True):
            here = Path(directory)
            real = here.resolve()
            # Stop only on a real cycle (a directory inside itself); the same target
            # reached by another path is walked again, since globs match by path.
            if any(parent.resolve() == real for parent in here.parents if root in parent.parents or parent == root):
                dirs[:] = []
                continue
            dirs[:] = [name for name in dirs if name != ".git"]
            seen += 1 + len(files)
            if seen > GLOB_WALK_LIMIT or time.monotonic() > deadline:
                return True
            for name in files:
                full = here / name
                relatives = {base: Path(os.path.relpath(full, base)).as_posix() for base in bases}
                if any(p.match(relatives[base]) for base in bases for p in patterns[base]) and (
                    SECRET_PATH_RE.search(" " + full.as_posix() + " ") or _secret_resolved(str(full), root)
                    or _secret_resolved(str(full.resolve()), root)
                ):
                    return True
    except (OSError, ValueError, RuntimeError, re.error):
        return True
    return False


def decide(payload: dict, policy: str, root: Path | str | None = None) -> str | None:
    """Return a deny reason, or None to let Claude Code's normal permissions decide.

    ``root`` is the permitted root pinned at launch (``--root``). The payload ``cwd`` follows
    every ``cd`` the agent makes, so it is only where relative paths start; without a pinned
    root it is the root too (the older behaviour)."""

    tool = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input") or {}
    cwd = Path(payload.get("cwd") or os.getcwd()).resolve()
    pinned = Path(root).resolve() if root else cwd
    if not _within(cwd, pinned):  # fail closed: the session has left the pinned root
        return _deny("the session is outside the working directory")
    if tool == "PowerShell" and policy == "branch":
        return _deny("PowerShell commands cannot be checked; use Bash")
    if tool in SHELL_TOOLS:
        reason = _command_reason(str(tool_input.get("command") or ""), _Ctx(pinned, policy, cwd))
        return _deny(reason) if reason else None
    # Grep/Glob select files by pattern too: `glob="**/.env"` reads what Read(.env) may not.
    if tool in {"Grep", "Glob"}:
        selector = tool_input.get("glob") if tool == "Grep" else tool_input.get("pattern")
        root = _resolve(str(tool_input.get("path") or "."), cwd) or cwd
        if isinstance(selector, str) and selector and _glob_selects_secret(selector, root, cwd, tool == "Glob"):
            return _deny("secret and credential files are off limits, also by glob")
        # A glob is walked file by file above; without one, a root such as ~ or ~/.claude is denied.
        if not (isinstance(selector, str) and selector) and _contains_secret(str(root), cwd):
            return _deny("searching a directory that holds secret or credential files is off limits")
        # Without a glob, Grep reads every file below the root (or every file of its `type`),
        # so that set is checked; an unknown type counts as every file.
        unfiltered = GREP_TYPE_GLOBS.get(str(tool_input.get("type") or ""), "**")
        if tool == "Grep" and not (isinstance(selector, str) and selector) and root.is_dir() and _glob_selects_secret(
            unfiltered, root, cwd, False
        ):
            return _deny("the search would read secret or credential files; narrow it with path or glob")
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if not isinstance(value, str) or not value:
            continue
        if SECRET_PATH_RE.search(" " + value + " ") or _secret_resolved(value, cwd):
            return _deny("secret and credential paths are off limits")
        if tool in WRITE_TOOLS:
            reason = _write_reason(value, _Ctx(pinned, policy, cwd))
            if reason:
                return _deny(reason)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PreToolUse guard for Book Dev dispatcher Claude runs.")
    parser.add_argument("--policy", choices=POLICIES, default="branch")
    parser.add_argument("--root", help="permitted root, pinned at launch; the payload cwd only sets the starting directory")
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        reason = decide(payload, args.policy, args.root)
    except Exception as exc:  # fail closed: an unreadable call is not allowed through
        print(_deny(f"could not check this tool call ({type(exc).__name__})"), file=sys.stderr)
        return 2
    if reason:
        json.dump({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
