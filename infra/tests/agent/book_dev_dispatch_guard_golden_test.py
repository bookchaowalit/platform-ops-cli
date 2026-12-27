#!/usr/bin/env python3
"""Differential test of the Book Dev dispatch guard on a generated set of shell commands.

The guard is a security check, so every decision it made before ``_segment_reason`` was split into steps has to
stay the same. This builds more than two thousand (command, policy, starting directory) cases from templates and
target paths (inside, outside, secret, symlinked, unresolvable ...) over a small temp tree, runs ``decide`` on each
(nothing is executed; the guard only reads the tree) and compares the deny reason, or None, with the record made
from the code before the split (a table of the distinct reasons and one index per case). Re-record only on
purpose: ``GOLDEN_RECORD=1 python3 infra/tests/agent/book_dev_dispatch_guard_golden_test.py``.
Everything is made up (this repository is public).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2] / "scripts" / "workflows"
sys.path.insert(0, str(WORKFLOWS))
import book_dev_dispatch_guard as guard  # noqa: E402

FIXTURE = Path(__file__).with_name("book_dev_dispatch_guard_golden.json")

TARGETS = [
    "f_new", "sub/out.txt", "sub/../file.txt", "../outside/x", "/tmp/x_abs", "/dev/null", ".git/config", "AGENTS.md",
    ".claude/settings.json", "link_in/x", "link_out/x", "$HOME/x", "$UNSET/x", "~/x", ".env", "notes.md",
    "sub/deep/", "dir_with_escape", "sub", "../outside", "link_out", "-", "2",
]
# One template per behaviour; "{t}" is replaced by each target.
TEMPLATES = [
    "printf x > {t}", "echo x >> {t}", "cat a &> {t}", "echo x 2> {t}", "echo x >&{t}", "cat < {t}",
    "tee {t}", "tee -a {t}", "touch {t}", "mkdir -p {t}", "truncate -s 0 {t}", "rm {t}", "rm -rf {t}", "rm -r {t}", "rm -f {t}",
    "chmod 600 {t}", "chown me {t}", "shred {t}", "rmdir {t}", "unlink {t}",
    "cp file.txt {t}", "cp -a sub {t}", "cp -r dir_with_escape {t}", "cp -rL dir_with_escape {t}", "cp -s file.txt {t}",
    "cp -l file.txt {t}", "cp -t {t} file.txt", "cp --target-directory={t} file.txt", "cp --symbolic-link file.txt {t}",
    "cp --archive dir_with_escape {t}", "cp -a link_out {t}", "cp -P link_out {t}", "cp --no-dereference link_in {t}",
    "install -m 644 file.txt {t}", "install -t {t} file.txt",
    "ln -s {t} lnk", "ln -s file.txt {t}", "ln -sr ../outside {t}", "ln file.txt {t}", "ln -T file.txt {t}",
    "ln -sn ../outside {t}", "ln --symbolic ../x {t}", "ln -s -t {t} file.txt", "ln -sf {t} sub/",
    "ln --no-target-directory file.txt {t}", "ln --relative -s {t} sub",
    "mv {t} dest", "mv file.txt {t}", "mv link_out {t}", "mv -t {t} file.txt", "mv dir_with_escape {t}", "mv --target-directory={t} x",
    "dd if=/dev/zero of={t}", "sed -i s/a/b/ {t}", "sed -i -e s/a/b/ {t}", "sed -n p {t}", "sed --in-place=.bak s/a/b/ {t}",
    "perl -pi -e s/a/b/ {t}", "perl -ne print {t}",
    "curl -o {t} http://x", "curl --output {t} http://x", "curl -O http://x", "wget -O {t} http://x", "wget -P {t} http://x",
    "curl -c {t} http://x", "curl --output-dir {t} -O http://x",
    "cat {t}", "ls {t}", "grep x {t}", "echo $(cat {t})", "echo `cat {t}`", "cd {t} && touch x", "cd {t}; printf x > y",
    "pushd {t} && rm -rf .", "(cd {t}; touch x); touch y",
    "bash -c 'touch {t}'", "sh -c \"printf x > {t}\"", "eval \"rm -rf {t}\"", "env A=1 touch {t}", "timeout 5 rm -rf {t}",
    "nice -n 5 touch {t}", "xargs rm -rf {t}", "nohup touch {t}", "command rm -rf {t}", "npx tee {t}",
    "npm exec -- touch {t}", "uv run touch {t}", "if true; then touch {t}; fi", "for i in 1; do touch {t}; done",
    "touch a && touch {t} || rm -rf {t}", "ls | tee {t}", "{ touch {t}; }",
]
FIXED = [
    "", "   ", "ls", "echo hello", "pwd", "true", "# comment", "echo 'unterminated", "echo \"a $(ls", "ls ; ; ls", "ls &&",
    "git status", "git status --porcelain", "git push", "git push --force", "git push -f origin main", "git push origin :x",
    "git push --delete origin x", "git -C sub status", "git -C .. status", "git -Csub log", "git -C /tmp status", "git -c core.x=y log",
    "git --git-dir=x log", "git --work-tree=x log", "git --exec-path=x log", "git --namespace=x log", "git --no-pager log",
    "git -p log", "git --paginate log", "git -P log", "git --version", "git --help", "git rebase -x ls", "git rebase -i HEAD~2",
    "git fetch -u", "git fetch origin", "git fetch --upload-pack=x", "git ls-remote origin", "git grep -O x", "git grep x",
    "git log --exec x", "git log --exe=x", "git log --output=out.txt", "git diff --output out.txt", "git commit -m x", "git commit -am x",
    "git reset --hard", "git reset --soft HEAD~1", "git clean -fd", "git checkout -b x", "git checkout main", "git checkout -- file.txt",
    "git branch -D x", "git branch -m x y", "git branch --delete x", "git branch -a", "git config alias.x y", "git stash", "git stash pop",
    "git remote add x y", "git tag v1", "git worktree add x", "git merge x", "git switch x", "git restore file.txt", "git rm file.txt",
    "git symbolic-ref HEAD", "git symbolic-ref HEAD refs/heads/x", "git symbolic-ref -d HEAD", "git update-ref -d x",
    "git filter-branch x", "git filter-repo", "git bogus", "git", "git -C", "git -C sub -C ../.. status", "git add . && git commit -m x",
    "git log --grep publish", "git show HEAD:file", "git cherry-pick x", "git revert x", "git apply x.patch", "git am x.patch",
    "GIT_SSH_COMMAND=x git fetch", "GIT_CONFIG_COUNT=1 git log", "EDITOR=vim git commit", "EDITOR=cat git commit", "PAGER=less git log",
    "GIT_DIR=x git log", "sudo ls", "sudo -u x ls", "su -c ls", "doas ls", "pkexec ls", "runuser -u x ls", "env", "env FOO=1", "env -i ls",
    "env -S ls", "env -u X ls", "env --chdir=/ ls", "env --unset=X ls", "env -- ls", "env FOO=1 BAR=2 ls", "printenv", "printenv HOME",
    "export", "export X=1", "declare -p", "declare x=1", "typeset", "set", "set -e", "set -euo pipefail; ls", "exec -a x ls", "exec ls",
    "timeout 5 ls", "timeout -s KILL 5 ls", "timeout 5m sudo ls", "nice ls", "ionice -c 3 ls", "stdbuf -o0 ls", "watch -n 1 ls",
    "flock -w 1 x ls", "setsid ls", "nohup ls", "time ls", "builtin cd ..", "command ls", "npx --package x y", "uvx --from x y",
    "xargs -I{} rm {}", "xargs -n 1 sudo ls", "bunx sudo ls", "pipx run x",
    "bash -c 'rm -rf /'", "sh -c 'echo x > ../x'", "bash -lc 'cd .. && touch x'", "bash -c", "bash script.sh", "bash", "zsh -c 'printenv'",
    "pwsh -EncodedCommand abc", "powershell -Command 'rm x'", "pwsh -ec abc", "bash -c 'sudo ls'", "dash -c 'ls'", "fish -c 'ls'",
    "bash -c 'bash -c \"bash -c \\\"bash -c \\\\\\\"bash -c ls\\\\\\\"\\\"\\\"'", "sh -ec 'touch ../x'", "bash --norc -c 'touch ../x'",
    "eval", "eval ls", "eval 'sudo ls'", "eval \"touch ../x\"", "$(touch ../x)", "echo $(touch ../x)", "echo `touch ../x`", "echo '$(touch ../x)'",
    "echo \"$(touch ../x)\"", "echo $(echo $(echo $(touch ../x)))", "echo $(cd ..; touch x)", "cat <<EOF\n$(touch ../x)\nEOF",
    "echo $'x' $(ls)", "cat <<'EOF'\n$(ls)\nEOF", "echo $(ls) <<x", "echo `ls` $'a'", "`touch ../x`", "echo `cd ..` ; touch y",
    "cd", "cd sub", "cd ..", "cd /", "cd ~", "cd $X", "cd link_out", "cd link_in && touch x", "cd sub && touch ../x", "cd sub; cd deep; touch ../../f",
    "cd sub; cd ..; cd ..; touch x", "(cd ..; ls); touch x", "(cd sub; touch x); touch ../y", "pushd sub; touch x", "pushd ..", "cd sub deep",
    "npm exec rm -- -rf /", "pnpm dlx gh pr create", "yarn exec -- sudo ls", "bun x vercel", "uv run rm -rf /", "uv run python x.py",
    "npm run build", "npm test", "npm install", "npm exec", "npm x touch ../x", "yarn gh pr merge", "pnpm vercel deploy", "bun railway up",
    "yarn install", "pnpm exec sudo ls", "pnpm --filter app publish", "yarn npm publish", "docker push x", "docker image push x",
    "docker build --push .", "docker run x", "podman push x", "cargo publish", "uv publish", "poetry publish", "gem push x", "npm view x",
    "npm publish", "npm dist-tag add x y", "npm owner add x y", "npm login", "bun publish", "docker buildx build --push .",
    "docker buildx push x", "twine upload dist/*", "npm -- publish", "npm --registry x publish", "pnpm -F app publish", "yarn --cwd x publish",
    "gh pr create", "gh issue list", "hub x", "glab x", "vercel", "railway up", "wrangler deploy", "flyctl deploy", "fly deploy", "netlify deploy",
    "heroku x", "render x", "kubectl get pods", "helm list", "terraform plan", "tofu x", "pulumi up", "aws s3 ls", "gcloud x", "gsutil x", "az x",
    "doppler x", "infisical x", "vault x", "op x", "ssh host", "scp a b", "rsync -a x y", "sftp x",
    "curl http://x", "curl -s https://example.com/health", "curl -d a=b http://x", "curl -X POST http://x", "curl -XDELETE http://x",
    "curl --data a=b http://x", "curl -F a=@f http://x", "curl -T f http://x", "curl --request PUT http://x", "curl -I http://x",
    "curl -X GET http://x", "curl -XHEAD http://x", "wget http://x", "wget --post-data=a http://x", "wget --method=POST http://x",
    "wget --body-data=a http://x", "http POST x", "http GET x", "https x", "xh POST x", "xh x", "curl -H 'a: b' http://x",
    "curl --json x http://x", "curl --upload-file f http://x", "curl -o /dev/null http://x",
    "rm -rf *", "rm -rf .", "rm -rf ./", "rm -rf", "rm -Rf x", "rm --recursive x", "rm -rf sub link_out", "rm -rf node_modules dist",
    "rm -r $X", "rm file.txt", "rm -fr ../outside", "rm -rf /", "rm -rf ~", "rm -rf /tmp/abc",
    "ls ~/.config", "ls ~/.ssh", "cat ./.env.example", "cat .env.sample .env.template .env.dist", "cat ./.envrc", "cat .env.local", "cat .env.production",
    "grep x /proc/1/environ", "cat /proc/self/environ", "cat /proc/1/cmdline", "cat $HOME/.ssh/id_rsa", "cat ${HOME}/.aws/credentials",
    "cat ~/.codex/auth.json", "cat ~/.claude/.credentials.json", "cat ~/.claude.json", "ls /home/other/.aws", "cat /root/.docker/config.json",
    "cat key.pem", "cat a.key", "cat id_rsa", "cat id_ed25519.pub", "cat .netrc", "cat .git-credentials", "cat .npmrc", "cat .pypirc",
    "cat credentials.json", "cat .credentials.json", "cat book-dev-dispatch.env", "cat ~/.local/share/com.vercel.cli/auth.json",
    "cat ../.ssh/id_rsa", "cat sub/../../.ssh/x", "cat .env.example .env", "echo $API_TOKEN", "echo ${GITHUB_TOKEN}", "echo $SECRET", "echo $MY_PASSWORD",
    "echo ${DB_PASSWD}", "echo $AWS_ACCESS_KEY", "echo $PRIVATE_KEY", "echo $GH_PAT", "echo $HOME", "echo $PATH", "echo $TOKENIZER", "echo \"$API_KEY\"",
    "echo '$API_TOKEN'", "FOO=$API_TOKEN ls", "cat file --token=x", "ls --config=~/.ssh/id_rsa", "ls x=~/.ssh/y", "ls ./a=../../.ssh/z",
    "for i in 1 2; do rm -rf /; done", "if true; then touch ../x; fi", "while true; do ls; done", "until false; do touch ../x; done",
    "case x in y) ls;; esac", "! ls", "{ touch ../x; }", "[[ -f x ]] && touch ../x", "function f { rm -rf /; }", "select x in a; do ls; done",
    "a=1 b=2 touch ../x", "FOO=1 sudo ls", "A=1", "ls && touch ../x", "ls || touch ../x", "ls | touch ../x", "ls |& touch ../x", "ls & touch ../x",
    "ls;touch ../x", "ls&&touch ../x", "(ls)", "(ls; touch ../x)", "((ls))", "ls\ntouch ../x", "ls > /dev/null", "ls > /dev/null 2>&1",
    "ls 2>&1 | tee ../x", "ls >> .git/HEAD", "ls > AGENTS.md", "ls > .claude/x", "ls > CLAUDE.local.md", "ls > .github/copilot-instructions.md",
    "ls > .github/agents/x.md", "ls > .cursor/rules", "ls > docs/AGENTS.md", "ls > sub/GEMINI.md", "ls > notes.md",
    "printf x > file.txt", "printf x > sub/new.txt", "printf x > sub/deep/new.txt", "echo x | tee sub/a sub/b", "echo x | tee sub/a ../b",
    "touch sub/a sub/b", "touch sub/a ../b", "chmod +x sub/a", "chmod 600 ../x", "chown me:me sub/a", "mkdir -p sub/x/y", "mkdir ../x",
    "cp file.txt sub/", "cp file.txt ../outside/", "cp -a sub sub2", "cp -a dir_with_escape sub2", "cp -r dir_with_escape sub2", "cp -rL dir_with_escape sub2",
    "cp -a link_out sub2", "cp -a link_in sub2", "cp -a sub/ok_link sub2", "cp -a sub sub2 sub3", "cp -t sub -a dir_with_escape", "cp -s ../outside x",
    "cp -s file.txt x", "cp -l file.txt x", "cp --link file.txt x", "cp --preserve=links file.txt x", "cp file.txt", "cp",
    "mv file.txt sub/", "mv file.txt ../outside/", "mv sub/ok_link .", "mv dir_with_escape sub/", "mv link_out sub/", "mv link_in sub/", "mv -t sub file.txt",
    "mv sub sub2", "mv", "mv x", "mv ../outside/x .",
    "ln -s ../outside x", "ln -s sub x", "ln -s /etc/passwd x", "ln -s file.txt sub/x", "ln -s ../file.txt sub/x", "ln -s ../../outside sub/x",
    "ln -sr ../outside sub/x", "ln -sr file.txt sub/x", "ln file.txt x", "ln ../outside/x x", "ln -s -t sub file.txt", "ln -s -t sub ../outside",
    "ln -sT file.txt link_in", "ln -sn ../outside link_in", "ln -sfn ../outside link_in", "ln -s ../outside link_in/", "ln -s ../outside sub",
    "ln -s ../outside $X", "ln -s a", "ln", "ln -s ../outside new_dir/x",
    "dd if=x of=sub/y", "dd if=x of=../y", "dd of=/dev/sda", "dd if=x", "sed -i 's/a/b/' file.txt", "sed -i 's/a/b/' ../x", "sed -i.bak s/a/b/ file.txt",
    "sed -ibak s/a/b/ file.txt", "sed -n p file.txt", "sed -i -f script.sed file.txt", "sed --in-place s/a/b/ ../x", "sed -i", "perl -i -pe s/a/b/ file.txt",
    "perl -pi -e s/a/b/ ../x", "perl x.pl", "curl -o sub/x http://x", "curl -o ../x http://x", "wget -O ../x http://x", "wget -O - http://x",
    "wget -P ../outside http://x", "curl -D ../h http://x", "curl --stderr ../e http://x", "wget -o ../log http://x", "wget -a ../log http://x",
    "ls link_in/x", "ls link_out/x", "tee link_out/x", "touch link_out/x", "touch link_in/x", "touch dir_with_escape/inner/x", "touch .git/x", "touch sub/.git/x",
    "touch AGENTS.md", "touch .claude/x", "touch sub/AGENTS.md", "touch CLAUDE.md", "touch GEMINI.md", "touch .agents/x", "touch .codex/x", "touch .gemini/x",
    "touch agents.md", "sudo.exe ls", "git.exe push", "rm.exe -r sub", "GIT.EXE status", "touch.exe ../x",
]


def _cases() -> list[tuple[str, str, str]]:
    commands = [template.replace("{t}", target) for template in TEMPLATES for target in TARGETS] + FIXED
    cases = []
    for index, command in enumerate(commands):
        for policy in ("branch", "release"):
            cases.append((command, policy, "root"))
        if index % 3 == 0:
            cases.append((command, "branch", "sub"))
        if index % 7 == 0:
            cases.append((command, "release", "sub"))
    return cases


def _tree(base: Path) -> Path:
    root = base / "root"
    for directory in ("sub/deep", "dir_with_escape", ".git", ".claude", "../outside"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    for name in ("file.txt", "notes.md", "AGENTS.md", ".env", "sub/a.txt"):
        (root / name).write_text("x")
    (base / "outside" / "secret.txt").write_text("x")
    (root / "link_in").symlink_to("sub")
    (root / "link_out").symlink_to("../outside")
    (root / "sub" / "ok_link").symlink_to("deep")
    (root / "dir_with_escape" / "inner").symlink_to("../../outside")
    return root


def run_cases() -> list[str | None]:
    with tempfile.TemporaryDirectory() as temp_dir:
        base = Path(temp_dir).resolve()
        root = _tree(base)
        out: list[str | None] = []
        for command, policy, where in _cases():
            cwd = root if where == "root" else root / "sub"
            payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
            try:
                reason = guard.decide(payload, policy, root)
            except Exception as err:  # an exception is part of the behaviour to keep
                reason = f"raised {type(err).__name__}"
            out.append(reason.replace(str(base), "<BASE>") if reason else None)
        return out


def _digest(items: list) -> str:
    return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode()).hexdigest()


def main() -> int:
    cases = _cases()
    assert len(cases) >= 500, len(cases)
    results = run_cases()
    table = sorted({r for r in results if r is not None})
    record = {"cases": len(cases), "cases_sha256": _digest([list(c) for c in cases]), "reasons": table,
              "outcomes": [-1 if r is None else table.index(r) for r in results]}
    if os.environ.get("GOLDEN_RECORD") == "1":
        FIXTURE.write_text(json.dumps(record, ensure_ascii=False, indent=0) + "\n")
        print(f"recorded {len(cases)} cases, {sum(r is not None for r in results)} denied, {len(table)} distinct reasons")
        return 0
    want = json.loads(FIXTURE.read_text())
    assert want["cases"] == record["cases"] and want["cases_sha256"] == record["cases_sha256"], "the generated cases changed"
    wanted = [None if i < 0 else want["reasons"][i] for i in want["outcomes"]]
    bad = [(cases[i], results[i], wanted[i]) for i in range(len(cases)) if results[i] != wanted[i]]
    assert not bad, f"{len(bad)} decisions changed, first: {bad[:3]}"
    print(f"{len(cases)} generated cases compared")
    print("Book Dev dispatch guard golden test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
