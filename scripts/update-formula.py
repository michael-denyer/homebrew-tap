"""Update only the pinned source, version and digest in the tap's formula."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time

UPSTREAM = "michael-denyer/pstack-claude"
TAP = "michael-denyer/homebrew-tap"
FORMULA = "Formula/open-pstack.rb"
VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
REQUIRED = {"Homebrew formula", "Gitleaks", "Workflow static analysis"}
ACTIONS = 15368
UPSTREAM_CI_WAIT_SECONDS = 6 * 60
UPSTREAM_CI_POLL_SECONDS = 15
PENDING_CI_STATUSES = {"queued", "in_progress", "waiting", "requested", "pending"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, app=False):
    env = os.environ.copy()
    app_token = env.pop("APP_TOKEN", None)
    if app:
        env["GH_TOKEN"] = app_token
    return subprocess.check_output(args, env=env, text=True).strip()


def api(path, *args, app=False):
    return json.loads(run("gh", "api", path, *args, app=app))


def version(text):
    require(re.fullmatch(VERSION, text), "Invalid release version")
    return tuple(map(int, text.split(".")))


def latest():
    release = api(f"repos/{UPSTREAM}/releases/latest")
    tag = release["tag_name"]
    require(not release["draft"] and not release["prerelease"] and tag.startswith("v"), "Expected stable release")
    version(tag[1:])
    sha = api(f"repos/{UPSTREAM}/commits/{tag}")["sha"]
    require(re.fullmatch("[0-9a-f]{40}", sha), "Invalid upstream commit")
    return tag, sha


def check_upstream(sha, wait_seconds=0):
    relation = api(f"repos/{UPSTREAM}/compare/main...{sha}")["status"]
    require(relation in ("behind", "identical"), "Release commit is outside upstream main")
    deadline = time.monotonic() + wait_seconds
    while True:
        runs = api(f"repos/{UPSTREAM}/actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}&per_page=1")["workflow_runs"]
        require(runs and runs[0]["head_sha"] == sha, f"Upstream CI run not found for {sha}")
        run_info = runs[0]
        status = run_info.get("status")
        conclusion = run_info.get("conclusion")
        run_id = run_info.get("id")
        if status == "completed":
            require(
                conclusion == "success",
                f"Upstream CI has not passed for {sha} (run {run_id}: {conclusion})",
            )
            return
        require(
            status in PENDING_CI_STATUSES,
            f"Upstream CI has unexpected status for {sha} (run {run_id}: {status})",
        )
        if wait_seconds <= 0:
            raise ValueError(f"Upstream CI has not passed for {sha} (run {run_id}: status={status})")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Upstream CI still {status} for {sha} (run {run_id}); the next run can retry")
        print(f"Waiting for upstream CI run {run_id} on {sha} ({status})", flush=True)
        time.sleep(min(UPSTREAM_CI_POLL_SECONDS, remaining))


def archive_digest(url, sha, ver):
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory, "source.tar.gz")
        run("curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
            "--proto-redir", "=https", "--connect-timeout", "15", "--max-time", "120",
            "--max-filesize", "52428800", "--output", str(archive), url)
        root = f"pstack-claude-{sha}/"
        with tarfile.open(archive, "r:gz") as tar:
            require(tar.getmember(root + "installer/bin/open-pstack.mjs").isfile(), "Missing installer")
            member = tar.getmember(root + "VERSION")
            require(member.isfile() and member.size < 100 and tar.extractfile(member).read().decode().strip() == ver,
                    "Archive version does not match release")
        with archive.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()


def validate_head(base, head, expected_blob):
    parents = run("git", "rev-list", "--parents", "-1", head).split()
    require(len(parents) == 2, "Update must be a single-parent commit")
    parent = parents[1]
    run("git", "merge-base", "--is-ancestor", parent, base)
    run("git", "diff", "--quiet", parent, base, "--", FORMULA)
    paths = run("git", "diff-tree", "--no-commit-id", "--name-only", "-r", parent, head)
    require(paths == FORMULA, "Update changes files outside the formula")
    require(run("git", "ls-tree", head, "--", FORMULA) == f"100644 blob {expected_blob}\t{FORMULA}",
            "Update formula differs from the independently computed formula")


def stage():
    tag, sha = latest()
    ver = tag[1:]
    formula = Path(FORMULA)
    original = formula.read_text()
    current = re.findall(r'^  version "([^"]+)"$', original, re.M)
    require(len(current) == 1, "Expected one formula version")
    url = f"https://github.com/{UPSTREAM}/archive/{sha}.tar.gz"
    if version(ver) == version(current[0]):
        require(f'  url "{url}"' in original.splitlines(), "Release tag moved at the installed version")
        print(f"Formula already at {tag}")
        return
    require(version(ver) > version(current[0]), "Refusing a downgrade")
    check_upstream(sha, wait_seconds=UPSTREAM_CI_WAIT_SECONDS)
    digest = archive_digest(url, sha, ver)
    updated = original
    for field, value in (("url", url), ("version", ver), ("sha256", digest)):
        updated, count = re.subn(rf'^  {field} "[^"]+"$', f'  {field} "{value}"', updated, flags=re.M)
        require(count == 1, f"Expected one {field} field")
    formula.write_text(updated)
    blob = run("git", "hash-object", FORMULA)
    base = run("git", "rev-parse", "HEAD")
    ref = "refs/heads/bump-open-pstack-" + tag
    if run("git", "ls-remote", "--heads", "origin", ref):
        run("git", "fetch", "--no-tags", "origin", ref)
        head = run("git", "rev-parse", "FETCH_HEAD")
        validate_head(base, head, blob)
    else:
        run("git", "add", "--", FORMULA)
        run("git", "-c", "user.name=github-actions[bot]", "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-m", f"Pin open-pstack {ver} to its tested commit")
        head = run("git", "rev-parse", "HEAD")
        validate_head(base, head, blob)
        # An empty lease creates the ref only if nobody raced us to it.
        run("git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "push", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"head={head}\ntag={tag}\nupstream_sha={sha}", file=out)


def check_pr(pr, branch, head, author):
    require(pr["state"] == "open" and not pr["draft"]
            and pr["head"]["repo"]["full_name"] == TAP and pr["base"]["repo"]["full_name"] == TAP
            and pr["head"]["sha"] == head and pr["head"]["ref"] == branch and pr["base"]["ref"] == "main"
            and pr["user"]["login"] == author, "PR identity, branch, state or head changed")


def green(rules, checks):
    required = {(check["context"], check.get("integration_id"))
                for rule in rules if rule["type"] == "required_status_checks"
                for check in rule["parameters"]["required_status_checks"]}
    require({(name, ACTIONS) for name in REQUIRED} <= required, "Tap safety rules missing or wrong source")
    for name, source in required:
        matching = [c for c in checks if c["name"] == name and source in (None, -1, c["app"]["id"])]
        if not matching:
            return False
        # filter=latest keeps one run per check suite, and a reopened PR adds a suite on the same head.
        newest = max(matching, key=lambda c: c["id"])
        if newest["status"] != "completed":
            return False
        require(newest["conclusion"] == "success", f"Required check did not pass: {name}")
    return True


def publish():
    head, tag, sha = (os.environ[k] for k in ("EXPECTED_HEAD", "RELEASE_TAG", "UPSTREAM_SHA"))
    require(re.fullmatch("[0-9a-f]{40}", head) and re.fullmatch("v" + VERSION, tag)
            and re.fullmatch("[0-9a-f]{40}", sha), "Invalid staged output")
    branch = "bump-open-pstack-" + tag
    author = os.environ["APP_SLUG"] + "[bot]"
    prefix = f"repos/{TAP}"
    prs = api(f"{prefix}/pulls?state=all&base=main&head={TAP.split('/')[0]}:{branch}")
    if prs:
        require(len(prs) == 1, "Ambiguous PR history for the staged branch")
        pr = prs[0]
    else:
        pr = api(f"{prefix}/pulls", "--method", "POST", "-f", "base=main", "-f", f"head={branch}",
                 "-f", f"title=Update open-pstack to {tag[1:]}",
                 "-f", f"body=Pin the formula to tested upstream release {tag} ({sha}).", app=True)
    check_pr(pr, branch, head, author)
    number = pr["number"]
    print(f"Waiting for required checks on {pr['html_url']} at {head}", flush=True)
    deadline = time.monotonic() + 30 * 60
    while time.monotonic() < deadline:
        check_pr(api(f"{prefix}/pulls/{number}"), branch, head, author)
        rules = api(f"{prefix}/rules/branches/main")
        pages = api(f"{prefix}/commits/{head}/check-runs?filter=latest&per_page=100", "--paginate", "--slurp")
        checks = [c for page in pages for c in page["check_runs"] if c["head_sha"] == head]
        if green(rules, checks):
            require(latest() == (tag, sha), "Upstream release changed while checks ran")
            check_upstream(sha)
            # GitHub atomically checks the PR head and enforces the live rulesets.
            merged = api(f"{prefix}/pulls/{number}/merge", "--method", "PUT", "-f", f"sha={head}",
                         "-f", "merge_method=squash", app=True)
            require(merged["merged"], "GitHub declined the merge")
            print(f"Merged {pr['html_url']} at {merged['sha']}")
            return
        time.sleep(15)
    raise TimeoutError("Required checks did not complete; the next run can resume this PR")


if __name__ == "__main__":
    {"stage": stage, "publish": publish}[sys.argv[1]]()
