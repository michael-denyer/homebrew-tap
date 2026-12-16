from contextlib import contextmanager
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("update", Path(__file__).parents[1] / "scripts/update-formula.py")
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)


@contextmanager
def temporary_checkout():
    previous = Path.cwd()
    with tempfile.TemporaryDirectory() as directory:
        os.chdir(directory)
        try:
            yield
        finally:
            os.chdir(previous)


class StageTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True).strip()

    def test_retry_accepts_only_expected_formula_commit(self):
        with temporary_checkout():
            self.git("init", "-q")
            self.git("config", "user.email", "test@example.invalid")
            self.git("config", "user.name", "test")
            formula = Path(update.FORMULA)
            formula.parent.mkdir()
            formula.write_text("old")
            self.git("add", ".")
            self.git("commit", "-qm", "base")
            base = self.git("rev-parse", "HEAD")
            formula.write_text("expected")
            self.git("commit", "-qam", "stage")
            head = self.git("rev-parse", "HEAD")
            blob = self.git("hash-object", str(formula))
            update.validate_head(base, head, blob)
            with self.assertRaises(ValueError):
                update.validate_head(base, head, self.git("rev-parse", base + ":" + str(formula)))
            Path("unrelated").touch()
            self.git("add", ".")
            self.git("commit", "--amend", "--no-edit", "-q")
            with self.assertRaises(ValueError):
                update.validate_head(base, self.git("rev-parse", "HEAD"), blob)
            self.git("switch", "-qc", "main-advanced", base)
            formula.write_text("other update")
            self.git("commit", "-qam", "main changed")
            with self.assertRaises(subprocess.CalledProcessError):
                update.validate_head(self.git("rev-parse", "HEAD"), head, blob)

    def test_same_version_retag_and_downgrade_are_rejected_before_staging(self):
        with temporary_checkout():
            formula = Path(update.FORMULA)
            formula.parent.mkdir()
            formula.write_text('  version "1.2.3"\n  url "original"\n')
            for tag in ("v1.2.3", "v1.2.2"):
                with self.subTest(tag=tag), patch.object(update, "latest", return_value=(tag, "a"*40)):
                    with self.assertRaises(ValueError):
                        update.stage()

    def test_archive_digest_enforces_curl_bounds_and_https(self):
        sha = "a" * 40
        ver = "1.2.3"
        recorded = []

        def fake_run(*args, app=False):
            recorded.append(args)
            out_path = Path(args[args.index("--output") + 1])
            with tarfile.open(out_path, "w:gz") as tar:
                for rel, payload in (
                    (f"pstack-claude-{sha}/installer/bin/open-pstack.mjs", b"#!/usr/bin/env node\n"),
                    (f"pstack-claude-{sha}/VERSION", f"{ver}\n".encode()),
                ):
                    info = tarfile.TarInfo(rel)
                    info.size = len(payload)
                    tar.addfile(info, io.BytesIO(payload))
            self._expected_digest = hashlib.sha256(out_path.read_bytes()).hexdigest()
            return ""

        url = f"https://github.com/{update.UPSTREAM}/archive/{sha}.tar.gz"
        with patch.object(update, "run", side_effect=fake_run):
            digest = update.archive_digest(url, sha, ver)
        self.assertEqual(digest, self._expected_digest)
        self.assertEqual(len(recorded), 1)
        cmd = recorded[0]
        self.assertEqual(cmd[0], "curl")
        for flag, value in (
            ("--proto", "=https"),
            ("--proto-redir", "=https"),
            ("--connect-timeout", "15"),
            ("--max-time", "120"),
            ("--max-filesize", "52428800"),
        ):
            idx = cmd.index(flag)
            self.assertEqual(cmd[idx + 1], value)

    def test_check_upstream_waits_for_in_progress_ci_when_allowed(self):
        sha = "a" * 40
        responses = [
            {"status": "identical"},
            {"workflow_runs": [{"id": 101, "head_sha": sha, "status": "queued", "conclusion": None}]},
            {"workflow_runs": [{"id": 101, "head_sha": sha, "status": "in_progress", "conclusion": None}]},
            {"workflow_runs": [{"id": 101, "head_sha": sha, "status": "completed", "conclusion": "success"}]},
        ]
        clock = [100.0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with patch.object(update, "api", side_effect=responses), \
                patch.object(update.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(update.time, "sleep", side_effect=fake_sleep) as mock_sleep:
            update.check_upstream(sha, wait_seconds=60)
        self.assertEqual(mock_sleep.call_count, 2)

    def test_check_upstream_fails_closed_without_waiting_on_terminal_or_disallowed_states(self):
        sha = "a" * 40
        cases = [
            ("missing run", [], 60, ValueError),
            ("wrong sha", [{"id": 1, "head_sha": "b" * 40, "status": "completed", "conclusion": "success"}], 60, ValueError),
            ("cancelled", [{"id": 2, "head_sha": sha, "status": "completed", "conclusion": "cancelled"}], 60, ValueError),
            ("failure", [{"id": 3, "head_sha": sha, "status": "completed", "conclusion": "failure"}], 60, ValueError),
            ("unknown status", [{"id": 4, "head_sha": sha, "status": None, "conclusion": None}], 60, ValueError),
            ("in_progress without wait", [{"id": 5, "head_sha": sha, "status": "in_progress", "conclusion": None}], 0, ValueError),
        ]
        for label, runs, wait_seconds, exc_type in cases:
            with self.subTest(label=label), \
                    patch.object(update, "api", side_effect=[{"status": "identical"}, {"workflow_runs": runs}]), \
                    patch.object(update.time, "sleep") as mock_sleep:
                with self.assertRaises(exc_type):
                    update.check_upstream(sha, wait_seconds=wait_seconds)
                mock_sleep.assert_not_called()

    def test_check_upstream_times_out_if_ci_stays_in_progress(self):
        sha = "a" * 40
        clock = [0.0]

        def fake_api(path, *args, app=False):
            if "/compare/" in path:
                return {"status": "identical"}
            return {"workflow_runs": [{"id": 99, "head_sha": sha, "status": "in_progress", "conclusion": None}]}

        def fake_sleep(seconds):
            clock[0] += seconds

        with patch.object(update, "api", side_effect=fake_api), \
                patch.object(update.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(update.time, "sleep", side_effect=fake_sleep) as mock_sleep:
            with self.assertRaises(TimeoutError):
                update.check_upstream(sha, wait_seconds=20)
        self.assertEqual([call.args[0] for call in mock_sleep.call_args_list], [15, 5])


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.head = "a" * 40
        self.sha = "b" * 40
        self.tag = "v1.2.3"
        self.branch = "bump-open-pstack-" + self.tag
        self.author = "formula[bot]"
        self.rules = [{"type": "required_status_checks", "parameters": {"required_status_checks":
            [{"context": name, "integration_id": update.ACTIONS} for name in sorted(update.REQUIRED)]}}]
        self.checks = [{"id": 100 + i, "name": name, "app": {"id": update.ACTIONS}, "status": "completed",
                        "conclusion": "success", "head_sha": self.head}
                       for i, name in enumerate(sorted(update.REQUIRED))]
        self.pr = {"number": 10, "html_url": "PR 10", "state": "open", "draft": False, "user": {"login": self.author},
                   "head": {"repo": {"full_name": update.TAP}, "sha": self.head, "ref": self.branch},
                   "base": {"repo": {"full_name": update.TAP}, "ref": "main"}}

    def test_checks_fail_closed(self):
        self.assertTrue(update.green(self.rules, self.checks))
        self.assertFalse(update.green(self.rules, self.checks[:-1]))
        with self.assertRaises(ValueError):
            update.green([], self.checks)
        self.rules[0]["parameters"]["required_status_checks"].append({"context":"New check","integration_id":111})
        self.assertFalse(update.green(self.rules, self.checks))
        self.checks.append(dict(self.checks[0], name="New check", app={"id":112}))
        self.assertFalse(update.green(self.rules, self.checks))
        self.checks[-1]["app"]["id"] = 111
        for conclusion in ("neutral", "skipped", "failure", "cancelled"):
            with self.subTest(conclusion=conclusion), self.assertRaises(ValueError):
                update.green(self.rules, [*self.checks[:-1], dict(self.checks[-1], conclusion=conclusion)])

    def test_only_the_newest_run_of_each_required_check_counts(self):
        # A closed and reopened PR keeps the earlier check suite's runs on the same head.
        formula = next(c for c in self.checks if c["name"] == "Homebrew formula")
        older = dict(formula, id=1, conclusion="cancelled")
        self.assertTrue(update.green(self.rules, [older, *self.checks]))
        with self.assertRaises(ValueError):
            update.green(self.rules, [*self.checks, dict(formula, id=999, conclusion="failure")])
        self.assertFalse(update.green(self.rules, [*self.checks, dict(formula, id=999, status="in_progress")]))
        impostor = dict(formula, id=999, app={"id": 111})
        with self.assertRaises(ValueError):
            update.green(self.rules, [*[c for c in self.checks if c is not formula],
                                      dict(formula, conclusion="cancelled"), impostor])

    def test_moved_head_wrong_repo_base_author_and_closed_pr_are_rejected(self):
        wrong = [dict(self.pr, head=dict(self.pr["head"], sha="0"*40)),
                 dict(self.pr, head=dict(self.pr["head"], repo={"full_name":"fork/tap"})),
                 dict(self.pr, base=dict(self.pr["base"], ref="other")),
                 dict(self.pr, user={"login":"someone"}), dict(self.pr, state="closed"), dict(self.pr, draft=True)]
        for pr in wrong:
            with self.subTest(pr=pr), self.assertRaises(ValueError):
                update.check_pr(pr, self.branch, self.head, self.author)

    def test_publish_creates_or_resumes_and_merges_only_checked_sha(self):
        for existing in (False, True):
            writes = []
            def github(path, *args, app=False):
                if app:
                    writes.append((path, args))
                    return {"merged":True, "sha":"c"*40} if path.endswith("/merge") else self.pr
                if "/pulls?" in path:
                    return [self.pr] if existing else []
                if path.endswith("/pulls/10"):
                    return self.pr
                if path.endswith("/rules/branches/main"):
                    return self.rules
                if "/commits/" + self.head + "/check-runs?" in path:
                    return [{"check_runs":self.checks}]
                self.fail(path)
            env = {"EXPECTED_HEAD":self.head, "RELEASE_TAG":self.tag, "UPSTREAM_SHA":self.sha, "APP_SLUG":"formula"}
            with patch.dict(os.environ,env), patch.object(update,"api",side_effect=github), \
                    patch.object(update,"latest",return_value=(self.tag,self.sha)), patch.object(update,"check_upstream"):
                update.publish()
            self.assertEqual(len(writes), 1 if existing else 2)
            self.assertTrue(writes[-1][0].endswith("/pulls/10/merge"))
            self.assertIn("sha="+self.head, writes[-1][1])

    def test_publish_rejects_malformed_upstream_sha_before_api_calls(self):
        bad_shas = [
            "",
            "a" * 39,
            "a" * 41,
            "A" * 40,
            "g" * 40,
            self.sha + "\n[injected](https://example.invalid)",
            "../" + "a" * 37,
        ]
        for bad_sha in bad_shas:
            env = {
                "EXPECTED_HEAD": self.head,
                "RELEASE_TAG": self.tag,
                "UPSTREAM_SHA": bad_sha,
                "APP_SLUG": "formula",
            }
            with self.subTest(bad_sha=bad_sha), patch.dict(os.environ, env), \
                    patch.object(update, "api") as mock_api:
                with self.assertRaises(ValueError):
                    update.publish()
                mock_api.assert_not_called()


class WorkflowParityTests(unittest.TestCase):
    def test_gitleaks_pre_commit_and_ci_versions_match(self):
        repo_root = Path(__file__).parents[1]
        pre_commit = (repo_root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        workflow = (repo_root / ".github/workflows/gitleaks.yml").read_text(encoding="utf-8")

        hook_match = re.search(
            r"repo:\s*https://github\.com/gitleaks/gitleaks\s+"
            r"rev:\s*(?:[0-9a-f]{40}\s*#\s*(?:frozen:\s*)?)?v(\d+\.\d+\.\d+)\b",
            pre_commit,
        )
        self.assertIsNotNone(hook_match, "Expected pinned gitleaks version in .pre-commit-config.yaml")

        ci_match = re.search(
            r"https://github\.com/gitleaks/gitleaks/releases/download/"
            r"v(\d+\.\d+\.\d+)/gitleaks_(\d+\.\d+\.\d+)_linux_x64\.tar\.gz",
            workflow,
        )
        self.assertIsNotNone(ci_match, "Expected pinned gitleaks release URL in .github/workflows/gitleaks.yml")
        self.assertEqual(ci_match.group(1), ci_match.group(2), "Gitleaks tag and archive version mismatch in CI")
        self.assertEqual(
            hook_match.group(1),
            ci_match.group(1),
            "Gitleaks version in .pre-commit-config.yaml must match .github/workflows/gitleaks.yml",
        )
