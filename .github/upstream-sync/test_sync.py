import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import sync


class GitFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="upstream-sync-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.fork = self.root / "fork"
        self.fork.mkdir()
        sync.git(self.fork, "init", "--quiet", "--initial-branch=main")
        self.commit(self.fork, "shared.txt", "common\n")
        self.upstream = self.root / "upstream"
        sync.git(self.root, "clone", "--quiet", str(self.fork), str(self.upstream))

    def commit(self, repo, name, content):
        (repo / name).write_text(content, encoding="utf-8", newline="\n")
        sync.git(repo, "add", name)
        sync.git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", name)
        return sync.sha(repo, "HEAD")

    def prepare(self, name="run", pulls=()):
        repo = self.root / name
        repo.mkdir()
        artifacts = self.root / f"{name}-artifacts"
        manifest = sync.prepare(repo, artifacts, str(self.fork), str(self.upstream), pulls)
        return repo, artifacts, manifest

    def test_already_included(self):
        base = self.commit(self.fork, "fork.txt", "custom\n")
        _, artifacts, manifest = self.prepare()
        self.assertEqual(manifest["mode"], "already-synced")
        self.assertEqual(manifest["base"], base)
        self.assertFalse(artifacts.exists())

    def test_fast_forward(self):
        source = self.commit(self.upstream, "feature.txt", "new feature\n")
        _, artifacts, manifest = self.prepare()
        self.assertEqual(manifest["mode"], "candidate")
        self.assertEqual(manifest["target"], source)
        self.assertTrue((artifacts / "candidate.bundle").is_file())

    def test_diverged_fork_keeps_both_histories_with_stable_head(self):
        base = self.commit(self.fork, "fork.txt", "custom\n")
        source = self.commit(self.upstream, "feature.txt", "new feature\n")
        repo, _, manifest = self.prepare()
        self.assertEqual(manifest["mode"], "candidate")
        self.assertTrue(sync.is_ancestor(repo, base, manifest["target"]))
        self.assertTrue(sync.is_ancestor(repo, source, manifest["target"]))
        self.assertEqual((repo / "fork.txt").read_text(), "custom\n")
        self.assertEqual((repo / "feature.txt").read_text(), "new feature\n")
        self.assertEqual(self.prepare("retry")[2]["target"], manifest["target"])
        self.assertEqual(sync.sha(self.fork, sync.MAIN), base)

    def test_conflict_bundles_upstream_head_and_lists_paths(self):
        base = self.commit(self.fork, "shared.txt", "custom\n")
        source = self.commit(self.upstream, "shared.txt", "upstream\n")
        _, artifacts, manifest = self.prepare()
        self.assertEqual(manifest["mode"], "conflict")
        self.assertEqual(manifest["conflicts"], ["shared.txt"])
        self.assertEqual(manifest["target"], source)
        sync.git(self.fork, "fetch", str(artifacts / "candidate.bundle"), sync.BUNDLE_REF)
        self.assertEqual(sync.sha(self.fork, "FETCH_HEAD"), source)
        self.assertEqual(sync.sha(self.fork, sync.MAIN), base)

    def test_go_and_frontend_verify_the_restored_sha(self):
        self.commit(self.fork, "fork.txt", "custom\n")
        self.commit(self.upstream, "feature.txt", "new feature\n")
        _, artifacts, prepared = self.prepare()
        candidate = self.root / "verification"
        sync.restore(candidate, artifacts, str(self.fork), checkout=True)
        commands = []

        def run_check(cwd, command, *, go_json):
            commands.append((command, sync.sha(candidate, "HEAD"), go_json))
            return 0, []

        with patch.object(sync, "run_check", side_effect=run_check):
            self.assertEqual(sync.verify(candidate, prepared["target"]), ("passed", []))
        self.assertIn((["make", "test-unit"], prepared["target"], True), commands)
        self.assertIn((["make", "test-integration"], prepared["target"], True), commands)
        self.assertIn((["make", "test-frontend"], prepared["target"], False), commands)

    def test_publish_pushes_exact_candidate_to_main(self):
        sync.git(self.fork, "config", "receive.denyCurrentBranch", "updateInstead")
        self.commit(self.fork, "fork.txt", "custom\n")
        self.commit(self.upstream, "feature.txt", "new feature\n")
        _, artifacts, prepared = self.prepare()
        publisher = self.root / "publisher"
        manifest = sync.restore(publisher, artifacts, str(self.fork), checkout=False)
        sync.push_main(publisher, str(self.fork), manifest)
        self.assertEqual(sync.sha(self.fork, sync.MAIN), prepared["target"])
        self.assertFalse((publisher / "feature.txt").exists())

    def test_publish_lease_preserves_concurrent_change(self):
        sync.git(self.fork, "config", "receive.denyCurrentBranch", "updateInstead")
        self.commit(self.upstream, "feature.txt", "new feature\n")
        repo, _, manifest = self.prepare()
        git = sync.git
        concurrent = []

        def advance_before_push(workdir, *args, **kwargs):
            if args[0] == "push":
                concurrent.append(self.commit(self.fork, "fork.txt", "new local commit\n"))
            return git(workdir, *args, **kwargs)

        with patch.object(sync, "git", side_effect=advance_before_push):
            sync.push_main(repo, str(self.fork), manifest)
        self.assertEqual(len(concurrent), 1)
        self.assertEqual(sync.sha(self.fork, sync.MAIN), concurrent[0])

    def test_conflict_opens_review_from_upstream_head(self):
        base = self.commit(self.fork, "shared.txt", "custom\n")
        source = self.commit(self.upstream, "shared.txt", "upstream\n")
        repo, _, manifest = self.prepare()
        url = "https://github.com/fixture/fork/pull/1"
        success = subprocess.CompletedProcess([], 0, stdout=json.dumps({"html_url": url}))
        with patch.object(sync, "review_pulls", return_value=[]), patch.object(sync, "github", return_value=success) as api:
            sync.open_review(repo, str(self.fork), "fixture/fork", manifest, [], "https://example.test/run")
        payload = api.call_args.kwargs["payload"]
        self.assertEqual(sync.remote_ref(repo, str(self.fork), f"refs/heads/{payload['head']}"), source)
        self.assertEqual(sync.sha(self.fork, sync.MAIN), base)
        self.assertIn("shared.txt", payload["body"])
        self.assertIn("https://example.test/run", payload["body"])
        self.assertIn("Create a merge commit", payload["body"])

    def test_failed_pr_request_reuses_candidate_branch_on_retry(self):
        base = self.commit(self.fork, "fork.txt", "custom\n")
        source = self.commit(self.upstream, "feature.txt", "new feature\n")
        repo, _, manifest = self.prepare()
        url = "https://github.com/fixture/fork/pull/1"
        diagnostics = ["Go unit tests: TestValue: sample_test.go:3: expected 8, got 7"]
        failure = subprocess.CompletedProcess([], 1, stderr="temporary API failure")
        success = subprocess.CompletedProcess([], 0, stdout=json.dumps({"html_url": url}))
        branch = f"{sync.REVIEW_PREFIX}{source}/{base}"
        ref = f"refs/heads/{branch}"
        with patch.object(sync, "review_pulls", return_value=[]), patch.object(sync, "github", return_value=failure):
            with self.assertRaises(subprocess.CalledProcessError):
                sync.open_review(repo, str(self.fork), "fixture/fork", manifest, diagnostics, "https://example.test/run")
        self.assertEqual(sync.remote_ref(repo, str(self.fork), ref), manifest["target"])
        retry, _, manifest = self.prepare("retry")
        with patch.object(sync, "review_pulls", return_value=[]), patch.object(sync, "github", return_value=success) as api:
            sync.open_review(retry, str(self.fork), "fixture/fork", manifest, diagnostics, "https://example.test/run")
        api.assert_called_once()
        body = api.call_args.kwargs["payload"]["body"]
        self.assertIn("sample_test.go:3", body)
        self.assertIn(manifest["target"], body)
        with patch.object(sync, "review_pulls", return_value=[{"state": "open", "html_url": url}]), patch.object(sync, "github") as api:
            sync.open_review(retry, str(self.fork), "fixture/fork", manifest, diagnostics, "https://example.test/run")
        api.assert_not_called()
        self.assertEqual(sync.sha(self.fork, sync.MAIN), base)

    def test_open_review_pauses_and_preserves_maintainer_commit(self):
        base = self.commit(self.fork, "fork.txt", "custom\n")
        source = self.commit(self.upstream, "feature.txt", "new feature\n")
        repo, _, manifest = self.prepare()
        branch = f"{sync.REVIEW_PREFIX}{source}/{base}"
        ref = f"refs/heads/{branch}"
        sync.git(repo, "push", str(self.fork), f"{manifest['target']}:{ref}")
        human = self.commit(repo, "manual.txt", "human fix\n")
        sync.git(repo, "push", str(self.fork), f"{human}:{ref}")
        self.commit(self.upstream, "next.txt", "newer upstream\n")

        _, artifacts, blocked = self.prepare("paused", [{
            "state": "open", "html_url": "https://example.test/pull/1", "head": {"ref": branch},
        }])
        self.assertEqual(blocked["mode"], "pending-review")
        self.assertFalse(artifacts.exists())
        self.assertEqual(sync.remote_ref(repo, str(self.fork), ref), human)

    def test_closed_unmerged_review_waits_for_a_new_source(self):
        base = self.commit(self.fork, "fork.txt", "custom\n")
        source = self.commit(self.upstream, "feature.txt", "new feature\n")
        closed = {
            "state": "closed", "merged_at": None, "html_url": "https://example.test/pull/1",
            "head": {"ref": f"{sync.REVIEW_PREFIX}{source}/{base}"},
        }
        _, artifacts, deferred = self.prepare("deferred", [closed])
        self.assertEqual(deferred["mode"], "deferred")
        self.assertFalse(artifacts.exists())

        newer = self.commit(self.upstream, "next.txt", "newer upstream\n")
        repo, _, manifest = self.prepare("resumed", [closed])
        self.assertEqual(manifest["mode"], "candidate")
        self.assertEqual(manifest["source"], newer)
        self.assertTrue(sync.is_ancestor(repo, source, manifest["target"]))

    def test_merged_review_advances_the_next_fork_base(self):
        sync.git(self.fork, "config", "receive.denyCurrentBranch", "updateInstead")
        base = self.commit(self.fork, "fork.txt", "custom\n")
        source = self.commit(self.upstream, "feature.txt", "new feature\n")
        repo, _, previous = self.prepare()
        sync.git(repo, "push", str(self.fork), f"{previous['target']}:{sync.MAIN}")
        closed = {
            "state": "closed", "merged_at": "2026-12-10T01:00:00Z", "html_url": "https://example.test/pull/1",
            "head": {"ref": f"{sync.REVIEW_PREFIX}{source}/{base}"},
        }
        _, _, current = self.prepare("merged", [closed])
        self.assertEqual(current["mode"], "already-synced")
        newer = self.commit(self.upstream, "next.txt", "newer upstream\n")
        _, _, next_run = self.prepare("next", [closed])
        self.assertEqual(next_run["base"], previous["target"])
        self.assertEqual(next_run["source"], newer)


class CheckDiagnostics(unittest.TestCase):
    def test_go_build_and_failing_test_locations(self):
        path = "example.test/check"
        diagnostics = sync.go_diagnostics(map(json.dumps, [
            {"ImportPath": path, "Action": "build-output", "Output": "./sample.go:2:27: cannot use string as int\n"},
            {"ImportPath": path, "Action": "build-fail"},
            {"Package": path, "Test": "TestValue", "Action": "output", "Output": "    sample_test.go:3: expected 8, got 7\n"},
            {"Package": path, "Test": "TestValue", "Action": "fail"},
        ]))
        self.assertEqual(diagnostics, ["./sample.go:2:27: cannot use string as int", "TestValue: sample_test.go:3: expected 8, got 7"])

    def test_frontend_type_error_and_assertion(self):
        self.assertEqual(sync.frontend_diagnostics([
            "src/Sample.vue(3,1): error TS2322: Type 'string' is not assignable to type 'number'.",
            " FAIL  sample.test.ts > reports a failing assertion",
            "AssertionError: expected 1 to be 2 // Object.is equality",
        ]), [
            "src/Sample.vue(3,1): error TS2322: Type 'string' is not assignable to type 'number'.",
            "sample.test.ts > reports a failing assertion: AssertionError: expected 1 to be 2 // Object.is equality",
        ])

    def test_dependency_and_network_failures_are_not_code_diagnostics(self):
        path = "example.test/check"
        self.assertEqual(sync.go_diagnostics(map(json.dumps, [
            {"ImportPath": path, "Action": "build-output", "Output": "sample.go:3:2: dial tcp: i/o timeout\n"},
            {"ImportPath": path, "Action": "build-fail"},
            {"Package": path, "Test": "TestDatabase", "Action": "output", "Output": "sample_test.go:3: connection refused\n"},
            {"Package": path, "Test": "TestDatabase", "Action": "fail"},
        ])), [])
        self.assertEqual(sync.frontend_diagnostics(["ERR_PNPM_FETCH_503: dependency download failed"]), [])
