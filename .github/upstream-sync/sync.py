import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


MAIN = "refs/heads/main"
BASE_REF = "refs/upstream-sync/base"
SOURCE_REF = "refs/upstream-sync/source"
BUNDLE_REF = "refs/heads/upstream-sync-candidate"
REVIEW_PREFIX = "upstream-sync/"
GO_LOCATION = re.compile(r"^\s*[^\r\n]+?\.go:\d+(?::\d+)?:\s+\S")
TYPE_ERROR = re.compile(r"^(?:.+\(\d+,\d+\): )?error TS\d+: ")
ENVIRONMENT_ERROR = re.compile(
    r"dial (?:tcp|udp|unix)|no such host|connection refused|i/o timeout|TLS handshake timeout|"
    r"no space left on device|cannot connect to the Docker daemon|failed to start container",
    re.IGNORECASE,
)


def git(repo, *args, check=True, env=None):
    return subprocess.run(
        ["git", *args], cwd=repo, check=check, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
    )


def sha(repo, ref):
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def is_ancestor(repo, older, newer):
    result = git(repo, "merge-base", "--is-ancestor", older, newer, check=False)
    if result.returncode == 1:
        return False
    result.check_returncode()
    return True


def prepare(repo, artifacts, fork, upstream, pulls=()):
    if blocked := blocking_review(pulls):
        return blocked
    git(repo, "init", "--quiet")
    git(repo, "fetch", "--no-tags", fork, f"{MAIN}:{BASE_REF}")
    git(repo, "fetch", "--no-tags", upstream, f"{MAIN}:{SOURCE_REF}")
    base = sha(repo, BASE_REF)
    source = sha(repo, SOURCE_REF)
    if is_ancestor(repo, source, base):
        return {"mode": "already-synced", "base": base, "source": source}
    if blocked := blocking_review(pulls, source):
        return {**blocked, "base": base, "source": source}

    git(repo, "checkout", "--quiet", "--detach", base)
    # The same pair of commits produces the same review head after a retry.
    parent_times = git(repo, "show", "-s", "--format=%ct", base, source).stdout.splitlines()
    timestamp = f"@{max(map(int, parent_times))} +0000"
    merge = git(
        repo, "-c", "user.name=Upstream Sync", "-c", "user.email=upstream-sync@users.noreply.github.com",
        "merge", "--ff", "--no-gpg-sign", "--no-edit", "-m", f"Merge upstream {source}", source,
        check=False, env={**os.environ, "GIT_AUTHOR_DATE": timestamp, "GIT_COMMITTER_DATE": timestamp},
    )
    if merge.returncode == 0:
        manifest = {"mode": "candidate", "base": base, "source": source, "target": sha(repo, "HEAD")}
    else:
        paths = git(repo, "diff", "--name-only", "--diff-filter=U", "-z").stdout.split("\0")
        conflicts = [path for path in paths if path]
        if not conflicts:
            merge.check_returncode()
        manifest = {"mode": "conflict", "base": base, "source": source, "target": source, "conflicts": conflicts}

    artifacts.mkdir(parents=True, exist_ok=True)
    git(repo, "update-ref", BUNDLE_REF, manifest["target"])
    git(repo, "bundle", "create", str(artifacts / "candidate.bundle"), BUNDLE_REF, f"^{base}")
    (artifacts / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def read_manifest(artifacts):
    manifest = json.loads((artifacts / "manifest.json").read_text(encoding="utf-8"))
    if manifest["mode"] not in ("candidate", "conflict") or any(
        not re.fullmatch(r"[0-9a-f]{40}", manifest[key]) for key in ("base", "source", "target")
    ):
        raise ValueError("Invalid upstream sync manifest")
    return manifest


def restore(repo, artifacts, fork, *, checkout):
    manifest = read_manifest(artifacts)
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "--quiet")
    git(repo, "fetch", "--no-tags", fork, f"{manifest['base']}:{BASE_REF}")
    git(repo, "fetch", "--no-tags", str(artifacts / "candidate.bundle"), f"{BUNDLE_REF}:{BUNDLE_REF}")
    target = sha(repo, BUNDLE_REF)
    if target != manifest["target"] or not is_ancestor(repo, manifest["source"], target):
        raise ValueError("Bundle does not contain the recorded upstream sync target")
    if manifest["mode"] == "candidate" and not is_ancestor(repo, manifest["base"], target):
        raise ValueError("Candidate does not preserve the fork base")
    if manifest["mode"] == "conflict" and target != manifest["source"]:
        raise ValueError("Conflict review must point to the upstream commit")
    if checkout:
        git(repo, "checkout", "--quiet", "--detach", target)
    return manifest


def go_diagnostics(lines):
    builds = {}
    tests = {}
    diagnostics = []
    for line in lines:
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        action = event.get("Action")
        if action == "build-output":
            builds.setdefault(event["ImportPath"], []).append(event["Output"].strip())
        elif action == "build-fail":
            messages = builds.pop(event["ImportPath"], [])
            if not any(ENVIRONMENT_ERROR.search(message) for message in messages):
                diagnostics.extend(message for message in messages if GO_LOCATION.match(message))
        elif test := event.get("Test"):
            key = (event["Package"], test)
            if action == "output" and (GO_LOCATION.match(event["Output"]) or ENVIRONMENT_ERROR.search(event["Output"])):
                tests.setdefault(key, []).append(event["Output"].strip())
            elif action in ("fail", "pass", "skip"):
                messages = tests.pop(key, [])
                if action == "fail" and not any(ENVIRONMENT_ERROR.search(message) for message in messages):
                    diagnostics.extend(f"{test}: {message}" for message in messages)
    return diagnostics


def frontend_diagnostics(lines):
    diagnostics = []
    failed_test = None
    for line in lines:
        line = line.strip()
        if TYPE_ERROR.match(line):
            diagnostics.append(line)
        elif line.startswith("FAIL "):
            failed_test = line.removeprefix("FAIL ").strip()
        elif failed_test and line.startswith("AssertionError:"):
            diagnostics.append(f"{failed_test}: {line}")
    return diagnostics


def run_check(cwd, command, *, go_json=False):
    env = os.environ.copy()
    for name in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STEP_SUMMARY"):
        env.pop(name, None)
    env.update(NO_COLOR="1", FORCE_COLOR="0")
    if go_json:
        env["GOFLAGS"] = f"{env.get('GOFLAGS', '')} -json".strip()
    lines = []
    with subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace",
    ) as process:
        for line in process.stdout:
            print(line, end="", flush=True)
            lines.append(line)
    return process.returncode, lines


def verify(repo, target):
    checks = (
        ("Compose checks", repo, ["sh", "deploy/tests/docker-compose-simple-mode-env-test.sh"], None),
        ("Go unit tests", repo / "backend", ["make", "test-unit"], go_diagnostics),
        ("Go integration tests", repo / "backend", ["make", "test-integration"], go_diagnostics),
        ("Frontend installation", repo / "frontend", ["pnpm", "install", "--frozen-lockfile"], None),
        ("Frontend checks", repo, ["make", "test-frontend"], frontend_diagnostics),
    )
    for name, cwd, command, diagnose in checks:
        if sha(repo, "HEAD") != target:
            raise ValueError("Checked-out SHA differs from the recorded candidate")
        print(f"{name} at {target}", flush=True)
        status, lines = run_check(cwd, command, go_json=diagnose is go_diagnostics)
        if status:
            diagnostics = diagnose(lines) if diagnose else []
            if diagnostics:
                return "code-failure", [f"{name}: {item[:320]}" for item in dict.fromkeys(diagnostics[:12])]
            return "environment-failure", [f"{name} exited with {status}. See the workflow log."]
    if sha(repo, "HEAD") != target:
        raise ValueError("Checked-out SHA changed during verification")
    return "passed", []


def remote_ref(repo, fork, ref):
    entry = git(repo, "ls-remote", "--refs", fork, ref).stdout.strip()
    return entry.split("\t", 1)[0] if entry else None


def push_main(repo, fork, manifest):
    base = manifest["base"]
    target = manifest["target"]
    if manifest["mode"] != "candidate" or not is_ancestor(repo, base, target):
        raise ValueError("The candidate must fast-forward the recorded fork base")
    current = remote_ref(repo, fork, MAIN)
    if current == target:
        print(f"Fork main already points to {target}")
        return
    if current != base:
        print(f"Fork main moved from {base} to {current}; ending this run")
        return

    # The lease checks the base on the server; the ancestry check ensures a fast-forward.
    result = git(repo, "push", f"--force-with-lease={MAIN}:{base}", fork, f"{target}:{MAIN}", check=False)
    if result.returncode:
        current = remote_ref(repo, fork, MAIN)
        if current == base:
            result.check_returncode()
        print(f"Fork main now points to {current}; ending this run")
        return
    print(f"Updated fork main from {base} to {target}")


def github(*args, payload=None, check=True):
    return subprocess.run(
        ["gh", "api", *args], check=check, input=json.dumps(payload) if payload is not None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
    )


def review_pulls(repository, state):
    pages = json.loads(github(
        "--method", "GET", f"repos/{repository}/pulls", "--paginate", "--slurp",
        "-f", f"state={state}", "-f", "base=main", "-f", "per_page=100",
    ).stdout)
    return [
        pull for page in pages for pull in page
        if (pull["head"]["repo"] or {}).get("full_name", "").casefold() == repository.casefold()
        and re.fullmatch(rf"{REVIEW_PREFIX}[0-9a-f]{{40}}/[0-9a-f]{{40}}", pull["head"]["ref"])
    ]


def blocking_review(pulls, source=None):
    pending = next((pull for pull in pulls if pull["state"] == "open"), None)
    if pending:
        return {"mode": "pending-review", "review": pending["html_url"]}
    if source:
        prefix = f"{REVIEW_PREFIX}{source}/"
        deferred = next((
            pull for pull in pulls
            if pull["state"] == "closed" and not pull["merged_at"] and pull["head"]["ref"].startswith(prefix)
        ), None)
        if deferred:
            return {"mode": "deferred", "review": deferred["html_url"]}
    return None


def review_body(manifest, diagnostics, run_url):
    if manifest["mode"] == "conflict":
        heading = "Git 合并冲突。请将 fork 的 `main` 合入这个分支并解决冲突。"
        details = manifest["conflicts"]
    else:
        heading = "候选提交的代码检查失败。请在这个分支修复后重跑检查。"
        details = diagnostics or ["从下方 Actions 运行查看失败诊断。"]
    lines = "\n".join("    " + item.replace("\r", "\\r").replace("\n", "\\n") for item in details)
    return (
        f"{heading}\n\n"
        f"- 上游提交 `{manifest['source']}`\n"
        f"- fork 基线 `{manifest['base']}`\n"
        f"- 待修分支的初始提交 `{manifest['target']}`\n"
        f"- [Actions 运行]({run_url})\n\n"
        f"{lines}\n\n"
        "Go 和前端检查通过后，使用 **Create a merge commit** 合入以保留上游提交历史。\n"
    )


def open_review(repo, fork, repository, manifest, diagnostics, run_url):
    if blocked := blocking_review(review_pulls(repository, "all"), manifest["source"]):
        print(json.dumps(blocked))
        return
    base = manifest["base"]
    target = manifest["target"]
    if remote_ref(repo, fork, MAIN) != base:
        print(f"Fork main moved after candidate preparation at {base}; ending this run")
        return

    branch = f"{REVIEW_PREFIX}{manifest['source']}/{base}"
    ref = f"refs/heads/{branch}"
    head = remote_ref(repo, fork, ref)
    if head is None:
        result = git(repo, "push", f"--force-with-lease={ref}:", fork, f"{target}:{ref}", check=False)
        if result.returncode and remote_ref(repo, fork, ref) != target:
            result.check_returncode()
    elif head != target:
        raise ValueError(f"Existing review branch {branch} has changed; its commits are preserved")

    result = github(
        "--method", "POST", f"repos/{repository}/pulls", "--input", "-",
        payload={
            "title": f"同步上游 {manifest['source'][:12]}（待修）",
            "head": branch,
            "base": "main",
            "body": review_body(manifest, diagnostics, run_url),
        }, check=False,
    )
    if result.returncode:
        pending = [pull for pull in review_pulls(repository, "open") if pull["head"]["ref"] == branch]
        if not pending:
            result.check_returncode()
        print(f"Sync review already open: {pending[0]['html_url']}")
    else:
        print(f"Opened sync review: {json.loads(result.stdout)['html_url']}")


def output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(f"{name}={value}\n")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("artifacts", type=Path)
    prep.add_argument("fork")
    prep.add_argument("upstream")
    checkout = commands.add_parser("restore")
    checkout.add_argument("artifacts", type=Path)
    checkout.add_argument("repo", type=Path)
    checkout.add_argument("fork")
    check = commands.add_parser("verify")
    check.add_argument("artifacts", type=Path)
    check.add_argument("repo", type=Path)
    publish = commands.add_parser("publish")
    publish.add_argument("artifacts", type=Path)
    publish.add_argument("fork")
    args = parser.parse_args()

    if args.command == "prepare":
        pulls = review_pulls(os.environ["GITHUB_REPOSITORY"], "all")
        with tempfile.TemporaryDirectory(prefix="upstream-sync-") as directory:
            manifest = prepare(Path(directory), args.artifacts.resolve(), args.fork, args.upstream, pulls)
        print(json.dumps(manifest))
        output("mode", manifest["mode"])
    elif args.command == "restore":
        manifest = restore(args.repo.resolve(), args.artifacts.resolve(), args.fork, checkout=True)
        print(f"Restored {manifest['target']}")
    elif args.command == "verify":
        manifest = read_manifest(args.artifacts)
        if manifest["mode"] != "candidate":
            raise ValueError("Verification requires a clean merge candidate")
        outcome, diagnostics = verify(args.repo, manifest["target"])
        print(f"Verification of {manifest['target']}: {outcome}")
        output("outcome", outcome)
        output("diagnostics", json.dumps(diagnostics))
        if outcome != "passed":
            sys.exit(1)
    else:
        repository = os.environ["GITHUB_REPOSITORY"]
        with tempfile.TemporaryDirectory(prefix="upstream-sync-push-") as directory:
            repo = Path(directory)
            manifest = restore(repo, args.artifacts.resolve(), args.fork, checkout=False)
            outcome = os.environ.get("SYNC_OUTCOME")
            if manifest["mode"] == "conflict" or outcome == "code-failure":
                run_url = f"{os.environ['GITHUB_SERVER_URL']}/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
                diagnostics = json.loads(os.environ.get("SYNC_DIAGNOSTICS") or "[]")
                open_review(repo, args.fork, repository, manifest, diagnostics, run_url)
            elif outcome == "passed":
                if blocked := blocking_review(review_pulls(repository, "all"), manifest["source"]):
                    print(json.dumps(blocked))
                else:
                    push_main(repo, args.fork, manifest)
            else:
                raise ValueError("Publication requires a verified candidate or a recorded code failure")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        print(error.stderr or error.stdout or f"{error.cmd[0]} exited with {error.returncode}", file=sys.stderr)
        sys.exit(1)
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
