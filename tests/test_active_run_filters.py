import unittest

from scheduler.probes import ACTIVE_RUN_STATES, existing_attempt


REPO = "chaonpu/Stock"
WORKFLOW = "run-a-share.yml"
SPEC = {"actionsSecret": "TOKEN"}
ENV = {"TOKEN": "test-read-only-token"}


def reader_factory(responses, seen):
    class Reader:
        def __init__(self, token):
            if token != ENV["TOKEN"]:
                raise AssertionError("unexpected synthetic token")
        def get(self, path):
            seen.append(path)
            status = path.split("?status=", 1)[1].split("&", 1)[0]
            value = responses.get(status, (0, []))
            if isinstance(value, Exception):
                raise value
            count, rows = value
            return {"total_count": count, "workflow_runs": rows}
    return Reader


class ExactStatusRunProbeTests(unittest.TestCase):
    def query(self, responses):
        paths = []
        outcome = existing_attempt(REPO, WORKFLOW, SPEC, ENV,
            reader_factory=reader_factory(responses, paths))
        return outcome, paths

    def test_all_five_filters_required_for_absence(self):
        r, paths = self.query({})
        self.assertEqual(r["status"], "no_active_run")
        self.assertEqual(r["read"], "readable")
        self.assertEqual(len(paths), 5)
        self.assertEqual({p.split("?status=")[1].split("&")[0] for p in paths},
                         set(ACTIVE_RUN_STATES))
        self.assertTrue(all(p.endswith("&per_page=1") for p in paths))

    def test_any_existing_active_status_blocks_dispatch(self):
        for status in ACTIVE_RUN_STATES:
            with self.subTest(status=status):
                r, paths = self.query({status: (1, [{"status": status}])})
                self.assertEqual(r["status"], "active")
                self.assertFalse(r["matchingTaskVerified"])
                self.assertLessEqual(len(paths), 5)

    def test_older_than_thirty_active_run_is_not_missed(self):
        r, _ = self.query({"waiting": (1, [{"status": "waiting", "id": 1001}])})
        self.assertEqual(r["status"], "active")

    def test_any_malformed_or_partial_status_probe_returns_unknown(self):
        cases = (
            (None, []), (-1, []), (True, []),
            (0, [{"status": "queued"}]),
            (1, []), (1, [{"status": "completed"}]),
        )
        for bad in cases:
            with self.subTest(bad=bad):
                r, _ = self.query({"pending": bad})
                self.assertEqual(r["status"], "unknown")
                self.assertNotEqual(r["status"], "no_active_run")

    def test_event_filter_excludes_push_only_regressions(self):
        paths = []
        reader = reader_factory({}, paths)
        result = existing_attempt(REPO, WORKFLOW, SPEC, ENV,
                                  event="workflow_dispatch",
                                  reader_factory=reader)
        self.assertEqual(result["status"], "no_active_run")
        self.assertEqual(len(paths), len(ACTIVE_RUN_STATES))
        self.assertTrue(all("&event=workflow_dispatch&per_page=1" in path
                            for path in paths))

    def test_event_filtered_manual_build_blocks_dispatch(self):
        paths = []
        responses = {"queued": (1, [{"status": "queued",
                                    "event": "workflow_dispatch"}])}
        result = existing_attempt(REPO, WORKFLOW, SPEC, ENV,
                                  event="workflow_dispatch",
                                  reader_factory=reader_factory(responses, paths))
        self.assertEqual(result["status"], "active")

    def test_event_filter_fails_closed_if_server_ignores_filter(self):
        paths = []
        responses = {"queued": (1, [{"status": "queued", "event": "push"}])}
        result = existing_attempt(REPO, WORKFLOW, SPEC, ENV,
                                  event="workflow_dispatch",
                                  reader_factory=reader_factory(responses, paths))
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "no_active_run")

    def test_unsupported_event_filter_cannot_claim_no_active_runs(self):
        result = existing_attempt(REPO, WORKFLOW, SPEC, ENV,
                                  event="push",
                                  reader_factory=lambda _: self.fail("unexpected query"))
        self.assertEqual(result["status"], "unknown")

    def test_network_failure_must_hold_without_inference(self):
        r, _ = self.query({"requested": TimeoutError("synthetic unavailable")})
        self.assertEqual(r["status"], "unknown")
        self.assertEqual(r["read"], "network_unavailable")

    def test_missing_actions_secret_holds(self):
        result = existing_attempt(REPO, WORKFLOW, SPEC, {},
            reader_factory=lambda token: self.fail("must not query"))
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["read"], "secret_missing")


class AndroidOrphanRunProbeTests(unittest.TestCase):
    repo = "anwpustudent-lab/Test"
    workflow = "android-cloud-verified.yml"
    orphan = {
        "id": 47899684783, "workflow_id": 387749996, "run_number": 106,
        "head_sha": "1c1f2dad79390859291660af2b41e02a47605ca5",
        "head_branch": "main", "path": ".github/workflows/android-cloud-verified.yml",
        "event": "workflow_dispatch", "run_attempt": 1, "status": "queued",
        "conclusion": None, "created_at": "2026-12-07T19:13:47Z",
        "updated_at": "2026-12-07T19:13:47Z",
    }

    def query(self, *, row=None, details=None, jobs=None, count=1,
              other_status=None, repo=None, workflow=None, event=None):
        paths = []
        row = self.orphan.copy() if row is None else row
        details = [self.orphan.copy(), self.orphan.copy()] if details is None else list(details)
        jobs = {"total_count": 0, "jobs": []} if jobs is None else jobs
        run_path = "/repos/" + self.repo + "/actions/runs/47899684783"

        class Reader:
            def __init__(inner, token):
                self.assertEqual(token, ENV["TOKEN"])

            def get(inner, path):
                paths.append(path)
                if path == run_path:
                    value = details.pop(0)
                elif path == run_path + "/jobs?filter=all&per_page=100":
                    value = jobs
                else:
                    status = path.split("?status=", 1)[1].split("&", 1)[0]
                    if status == "queued":
                        value = {"total_count": count, "workflow_runs": [row]}
                    elif status == other_status:
                        value = {"total_count": 1, "workflow_runs": [{"status": status}]}
                    else:
                        value = {"total_count": 0, "workflow_runs": []}
                if isinstance(value, Exception):
                    raise value
                return value

        result = existing_attempt(repo or self.repo, workflow or self.workflow,
                                  SPEC, ENV, event=event, reader_factory=Reader)
        return result, paths

    def test_only_exact_unstarted_orphan_allows_dispatch(self):
        result, paths = self.query()
        self.assertEqual(result["status"], "no_active_run")
        self.assertEqual(result["read"], "readable")
        self.assertEqual(sum("?status=" in p for p in paths), 5)
        self.assertEqual(sum(p.endswith("/actions/runs/47899684783") for p in paths), 2)
        self.assertEqual(sum("/jobs?filter=all" in p for p in paths), 1)

    def test_second_queued_run_is_not_ignored(self):
        result, paths = self.query(count=2)
        self.assertEqual(result["status"], "active")
        self.assertEqual(len(paths), 1)

    def test_other_active_states_still_block(self):
        for status in ACTIVE_RUN_STATES:
            if status != "queued":
                with self.subTest(status=status):
                    result, _ = self.query(other_status=status)
                    self.assertEqual(result["status"], "active")

    def test_different_run_identity_and_missing_fields_block(self):
        for key, value in self.orphan.items():
            with self.subTest(key=key):
                row = self.orphan.copy()
                row.pop(key)
                result, _ = self.query(row=row)
                self.assertNotEqual(result["status"], "no_active_run")
                if key != "status":
                    row = dict(self.orphan, **{key: "different"})
                    result, _ = self.query(row=row)
                    self.assertNotEqual(result["status"], "no_active_run")

    def test_detail_change_or_rerun_blocks(self):
        for detail in (dict(self.orphan, run_attempt=2),
                       dict(self.orphan, status="in_progress"),
                       dict(self.orphan, updated_at="2026-12-08T01:00:00Z")):
            for details in ([detail], [self.orphan.copy(), detail]):
                with self.subTest(detail=detail):
                    result, _ = self.query(details=details)
                    self.assertEqual(result["status"], "active")

    def test_nonempty_or_inconsistent_jobs_block(self):
        for jobs in ({"total_count": 1, "jobs": [{"id": 1}]},
                     {"total_count": 0, "jobs": [{"id": 1}]},
                     {"total_count": False, "jobs": []},
                     {"total_count": 0}, {}):
            with self.subTest(jobs=jobs):
                result, _ = self.query(jobs=jobs)
                self.assertEqual(result["status"], "active")

    def test_unreadable_metadata_fails_closed(self):
        for kw in ({"details": [TimeoutError()]}, {"jobs": TimeoutError()},
                   {"details": [self.orphan.copy(), TimeoutError()]}):
            with self.subTest(kw=kw):
                result, _ = self.query(**kw)
                self.assertEqual(result["status"], "unknown")

    def test_other_repository_workflow_or_event_never_excluded(self):
        for kw in ({"repo": "chaonpu/Stock"},
                   {"workflow": "test-self-hosted.yml"},
                   {"event": "workflow_dispatch"}):
            with self.subTest(kw=kw):
                result, paths = self.query(**kw)
                self.assertEqual(result["status"], "active")
                self.assertEqual(len(paths), 1)


if __name__ == "__main__":
    unittest.main()
