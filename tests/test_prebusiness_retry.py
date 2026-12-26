"""Regression cases for one-shot attested pre-business Git-route recovery."""
import base64
from copy import deepcopy
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

from scheduler.production_ports import ProductionPorts
from scheduler.production_registry import RegistryGuard, validate
from scheduler import production_coordinator as c
from tests.production_fixtures import idle_config

DAY = "2026-10-26"
TASK = "stock_a"
KEY = TASK + ":" + DAY
SHA = "96d6f256f130aa1987d2af02ba3c808bac4e0885"
RUN = 40284175857
OWNER = 40283227241
ROUTE = "Prepare verified job-scoped GitHub route before Windows checkout"


def data():
    cfg = idle_config()
    assert cfg["dispatchEnabled"] is False
    row = {
        "id": KEY, "task": TASK, "repo": "chaonpu/Stock",
        "workflow": "run-a-share.yml", "route": "windows",
        "status": "hold", "coordinatorRunId": OWNER, "runId": RUN,
        "sourceSha": SHA, "publicationMode": "formal",
        "createdAt": "2026-10-26T07:10:11+00:00",
        "updatedAt": "2026-10-26T07:14:17+00:00",
    }
    state = {"schema": 1, "tasks": [row]}
    validate(cfg, state)
    return cfg, state


def run():
    return {
        "id": RUN, "repository": {"full_name": "chaonpu/Stock"},
        "path": ".github/workflows/run-a-share.yml@refs/heads/main",
        "event": "workflow_dispatch", "head_branch": "main",
        "head_sha": SHA, "run_attempt": 1,
        "created_at": "2026-10-26T07:10:19Z",
        "actor": {"login": "chaonpu"},
        "status": "completed", "conclusion": "failure",
    }


def jobs():
    return {"total_count": 1, "jobs": [{
        "run_id": RUN, "name": f"effect-v1:{KEY}:{OWNER}:formal",
        "status": "completed", "conclusion": "failure",
        "steps": [
            {"name": ROUTE, "conclusion": "failure"},
            {"name": "Run A-share strategy with retry", "conclusion": "skipped"},
            {"name": "Publish verified snapshot and ledger to private database", "conclusion": "skipped"},
            {"name": "Save successful strategy state", "conclusion": "skipped"},
            {"name": "Verify and attest published ledger receipt", "conclusion": "skipped"},
            {"name": "Send A-share mail only after verified ledger publication", "conclusion": "skipped"},
            {"name": "Complete job", "conclusion": "success"},
        ],
    }]}


class RecoveryTests(unittest.TestCase):
    def fixture(self, *, state=None, run_value=None, job_value=None):
        cfg, original = data()
        memory = [deepcopy(original if state is None else state)]
        target = ProductionPorts.__new__(ProductionPorts)
        target.env = {"GH_TOKEN": "synthetic"}
        target.load = Mock(side_effect=lambda: (cfg, deepcopy(memory[0]), "a" * 40))
        target.run = Mock(return_value=run() if run_value is None else run_value)
        reader = Mock()
        reader.get.return_value = jobs() if job_value is None else job_value
        target.private_reader = Mock(return_value=reader)

        def requester(token, method, path, body):
            self.assertEqual(method, "PUT")
            self.assertEqual(body["sha"], "a" * 40)
            self.assertIn("/contents/state/tasks.json", path)
            memory[0] = json.loads(base64.b64decode(body["content"]).decode())
            return {"content": {"sha": "b" * 40}}

        target.requester = Mock(side_effect=requester)
        return cfg, target, memory

    def retire(self, obj):
        with patch("scheduler.production_ports.context", return_value=OWNER):
            return obj.retire_prebusiness_hold(TASK, DAY)

    def cloud_fixture(self, *, job_value=None, run_value=None, listing_value=None):
        cfg, original = data()
        old = deepcopy(original["tasks"][0])
        old["route"] = "cloud"
        old["status"] = "reserved"
        old.pop("runId")
        memory = [{"schema": 1, "tasks": [old]}]
        validate(cfg, memory[0])
        target = ProductionPorts.__new__(ProductionPorts)
        target.env = {"GH_TOKEN": "synthetic"}
        target.load = Mock(side_effect=lambda: (cfg, deepcopy(memory[0]), "a" * 40))
        proof = run() if run_value is None else run_value
        target.run = Mock(return_value=proof)
        failure = {"total_count": 1, "jobs": [{
            "run_id": RUN, "name": f"effect-v1:{KEY}:{OWNER}:formal",
            "status": "completed", "conclusion": "failure",
            "steps": [
                {"name": "Admit exact RUNNER task and Stock run binding before coordinated business",
                 "conclusion": "failure"},
                {"name": "Run A-share strategy with retry", "conclusion": "skipped"},
                {"name": "Publish verified snapshot and ledger to private database", "conclusion": "skipped"},
                {"name": "Save successful strategy state", "conclusion": "skipped"},
                {"name": "Verify and attest published ledger receipt", "conclusion": "skipped"},
                {"name": "Complete job", "conclusion": "success"},
            ],
        }]}
        if job_value is not None:
            failure = job_value
        run_list = {"total_count": 1, "workflow_runs": [run()]}
        if listing_value is not None:
            run_list = listing_value
        reader = Mock()
        reader.get.side_effect = lambda path: (
            deepcopy(failure) if path.endswith(f"/actions/runs/{RUN}/jobs?filter=latest&per_page=100")
            else {"id": OWNER, "repository": {"full_name": "chaonpu/Runner"},
                  "path": ".github/workflows/production-dispatch.yml",
                  "event": "workflow_dispatch", "head_branch": "main",
                  "run_attempt": 1, "status": "completed", "conclusion": "failure"}
            if path.endswith(f"/actions/runs/{OWNER}") else deepcopy(run_list))
        target.private_reader = Mock(return_value=reader)
        def requester(token, method, path, body):
            self.assertEqual(method, "PUT")
            memory[0] = json.loads(base64.b64decode(body["content"]).decode())
            return {"content": {"sha": "b" * 40}}
        target.requester = Mock(side_effect=requester)
        return cfg, target, memory, failure

    def test_cloud_admission_failure_archived_only_after_exact_job_proof(self):
        cfg, target, memory, _ = self.cloud_fixture()
        result = self.retire(target)
        self.assertEqual(result["originalRunId"], RUN)
        self.assertEqual(result["dispatches"], 0)
        self.assertEqual(memory[0]["tasks"], [])
        old = memory[0]["retiredPrebusinessFailures"][0]
        self.assertEqual((old["status"], old["runId"], old["route"]),
                         ("hold", RUN, "cloud"))
        validate(cfg, memory[0])
        target.requester.assert_called_once()

    def test_bound_cloud_hold_is_recoverable_only_for_same_original_run(self):
        for bound in (RUN, RUN + 1):
            with self.subTest(bound=bound):
                cfg, target, memory, _ = self.cloud_fixture()
                memory[0]["tasks"][0].update(status="hold", runId=bound)
                if bound == RUN:
                    proof = self.retire(target)
                    self.assertEqual(proof["originalRunId"], RUN)
                    self.assertEqual(memory[0]["retiredPrebusinessFailures"][0]["runId"], RUN)
                    self.assertEqual(memory[0]["tasks"], [])
                    target.requester.assert_called_once()
                else:
                    with self.assertRaisesRegex(RegistryGuard, "cloud_original_bound_run_mismatch"):
                        self.retire(target)
                    target.requester.assert_not_called()

    def test_bound_us_cloud_hold_accepts_dedicated_coordinator_only_for_us(self):
        cfg, target, memory, failure = self.cloud_fixture()
        row = memory[0]["tasks"][0]
        row.update(id="stock_us:" + DAY, task="stock_us", workflow="run-us.yml",
                   status="hold", runId=RUN)
        failure["jobs"][0]["name"] = f"effect-v1:stock_us:{DAY}:{OWNER}:formal"
        failure["jobs"][0]["steps"][1]["name"] = "Run US strategy with retry"
        proof = run()
        proof["path"] = ".github/workflows/run-us.yml@main"
        target.run.return_value = proof
        coordinator = {"id": OWNER, "repository": {"full_name": "chaonpu/Runner"},
                       "path": ".github/workflows/stock-us.yml",
                       "event": "workflow_dispatch", "head_branch": "main",
                       "run_attempt": 1, "status": "completed", "conclusion": "failure",
                       "inputs": {"execute": True}}
        target.private_reader.return_value.get.side_effect = lambda path: (
            failure if "/jobs?" in path else coordinator if path.endswith(f"/actions/runs/{OWNER}")
            else {"total_count": 1, "workflow_runs": [proof]})
        with patch("scheduler.production_ports.context", return_value=OWNER):
            result = target.retire_prebusiness_hold("stock_us", DAY)
        self.assertEqual(result["originalRunId"], RUN)
        self.assertEqual(memory[0]["tasks"], [])
        target.requester.assert_called_once()

    def test_bound_cloud_hold_denies_any_post_gate_business_or_unapproved_cleanup(self):
        for name in ("Send A-share mail only after verified ledger publication",
                     "Reconcile verified A-share ledger projection", "Post unexpected mutation"):
            with self.subTest(name=name):
                cfg, target, memory, failure = self.cloud_fixture()
                memory[0]["tasks"][0].update(status="hold", runId=RUN)
                failure["jobs"][0]["steps"].insert(-1, {"name": name, "conclusion": "success"})
                with self.assertRaises(RegistryGuard):
                    self.retire(target)
                target.requester.assert_not_called()

    def test_cloud_admission_recovery_rejects_effect_or_unknown_job(self):
        for variant in ("business_started", "other_job", "missing_run"):
            with self.subTest(variant=variant):
                cfg, target, memory, failure = self.cloud_fixture()
                if variant == "business_started":
                    failure["jobs"][0]["steps"][1]["conclusion"] = "success"
                    target.private_reader.return_value.get.side_effect = lambda path: (
                        failure if "/jobs?" in path else
                        {"total_count": 1, "workflow_runs": [run()]})
                elif variant == "other_job":
                    failure["jobs"][0]["name"] = "effect-v1:stock_a:other:1:formal"
                    target.private_reader.return_value.get.side_effect = lambda path: (
                        failure if "/jobs?" in path else
                        {"total_count": 1, "workflow_runs": [run()]})
                else:
                    target.private_reader.return_value.get.side_effect = lambda path: (
                        {"total_count": 0, "workflow_runs": []})
                with self.assertRaises(RegistryGuard):
                    self.retire(target)
                target.requester.assert_not_called()
                self.assertEqual(memory[0]["tasks"][0]["status"], "reserved")

    def test_verified_route_failure_is_archived_and_retry_unblocked(self):
        cfg, obj, memory = self.fixture()
        result = self.retire(obj)
        self.assertTrue(result["archived"])
        self.assertEqual(result["dispatches"], 0)
        self.assertEqual(result["originalRunId"], RUN)
        self.assertEqual(memory[0]["tasks"], [])
        self.assertEqual(memory[0]["retiredPrebusinessFailures"], data()[1]["tasks"])
        self.assertIs(validate(cfg, memory[0]), memory[0])
        obj.requester.assert_called_once()

    def setup_jobs(self):
        trace = jobs()
        trace["jobs"][0]["steps"] = [{"name": "Set up job", "number": 1,
            "status": "completed", "conclusion": "failure"}]
        return trace

    def test_setup_download_failure_archives_original_without_dispatch(self):
        cfg, obj, memory = self.fixture(job_value=self.setup_jobs())
        proof = self.retire(obj)
        self.assertEqual(proof["dispatches"], 0)
        self.assertFalse(proof["businessVerified"])
        self.assertEqual(memory[0]["tasks"], [])
        self.assertEqual(memory[0]["retiredPrebusinessFailures"], data()[1]["tasks"])
        self.assertIs(validate(cfg, memory[0]), memory[0])
        obj.requester.assert_called_once()

    def test_setup_failure_with_any_additional_step_or_incomplete_trace_denied(self):
        traces = []
        for key, value in (("number", 2), ("status", "in_progress"),
                           ("conclusion", "success"), ("name", "Unknown setup")):
            trace = self.setup_jobs()
            trace["jobs"][0]["steps"][0][key] = value
            traces.append(trace)
        for conclusion in ("success", "failure", "skipped"):
            trace = self.setup_jobs()
            trace["jobs"][0]["steps"].append({
                "name": "Run A-share strategy with retry", "conclusion": conclusion})
            traces.append(trace)
        empty = self.setup_jobs()
        empty["jobs"][0]["steps"] = []
        traces.append(empty)
        for trace in traces:
            with self.subTest(trace=trace):
                _, obj, memory = self.fixture(job_value=trace)
                with self.assertRaises(RegistryGuard):
                    self.retire(obj)
                obj.requester.assert_not_called()

    def test_setup_recovery_is_still_once_per_session(self):
        _, obj, memory = self.fixture(job_value=self.setup_jobs())
        self.retire(obj)
        memory[0]["tasks"] = deepcopy(data()[1]["tasks"])
        with self.assertRaisesRegex(RegistryGuard, "once_per_session"):
            self.retire(obj)
        self.assertEqual(obj.requester.call_count, 1)

    def test_second_recovery_for_same_session_denied(self):
        cfg, obj, memory = self.fixture()
        self.retire(obj)
        memory[0]["tasks"] = [deepcopy(data()[1]["tasks"][0])]
        with self.assertRaisesRegex(RegistryGuard, "once_per_session"):
            self.retire(obj)
        self.assertEqual(obj.requester.call_count, 1)

    def test_denies_uncertain_or_changed_run_without_writes(self):
        scenarios = []
        for key, value in [("run_attempt", 2), ("head_sha", "f"*40),
                           ("status", "in_progress"), ("conclusion", "cancelled"),
                           ("path", ".github/workflows/run-us.yml@main")]:
            evidence = run()
            evidence[key] = value
            scenarios.append((key, evidence, jobs()))
        stale = jobs()
        stale["jobs"][0]["steps"][1]["conclusion"] = "success"
        scenarios.append(("strategy_executed", run(), stale))
        foreign = jobs()
        foreign["jobs"][0]["steps"][0]["name"] = "Unknown failed phase"
        scenarios.append(("unknown_failure", run(), foreign))
        post = jobs()
        post["jobs"][0]["steps"].insert(1, {
            "name": "Unexpected write", "conclusion": "success",
        })
        scenarios.append(("post_failure_work", run(), post))
        for label, evidence, job_trace in scenarios:
            with self.subTest(label=label):
                _, obj, memory = self.fixture(run_value=evidence, job_value=job_trace)
                with self.assertRaises(RegistryGuard):
                    self.retire(obj)
                obj.requester.assert_not_called()
                self.assertNotIn("retiredPrebusinessFailures", memory[0])

    def database_jobs(self, *, market="a", failure="Refresh verified Git route before Windows win_db retry 2"):
        """Realistic GitHub job step conclusions around failed checkout@v7.

        checkout uses continue-on-error: job API reports 'success' for a step
        whose *outcome* was failure. Only failing transport refresh is decisive.
        """
        record = jobs()
        trace = [
            {"name": "Verify bounded Windows Stock source recovery before strategy",
             "conclusion": "success"},
            {"name": "Verify private database write token", "conclusion": "success"},
            {"name": "Restore exact private database from same-session verified Windows cache",
             "conclusion": "success"},
            {"name": "Windows private database checkout attempt 1 (pre-business only)",
             "conclusion": "success"},
            {"name": "Windows private database connection backoff after failed attempt 1",
             "conclusion": "success"},
            {"name": failure, "conclusion": "failure"},
            {"name": "Windows private database checkout attempt 2 (pre-business only)",
             "conclusion": "skipped"},
            {"name": "Verify bounded Windows private database recovery before strategy",
             "conclusion": "skipped"},
            {"name": "Run A-share strategy with retry", "conclusion": "skipped"},
            {"name": "Run US strategy with retry", "conclusion": "skipped"},
            {"name": "Verify approved mobile HTML full report", "conclusion": "skipped"},
            {"name": "Verify private snapshot contract", "conclusion": "skipped"},
            {"name": "Publish verified snapshot and ledger to private database",
             "conclusion": "skipped"},
            {"name": "Synchronize coordinated inputs to the confirmed settled ledger",
             "conclusion": "skipped"},
            {"name": "Save successful strategy state", "conclusion": "skipped"},
            {"name": "Verify and attest published ledger receipt", "conclusion": "skipped"},
            {"name": "Send A-share mail only after verified ledger publication",
             "conclusion": "skipped"},
            {"name": "Save failure-safe caches", "conclusion": "skipped"},
            {"name": "Post Windows private database checkout attempt 1 (pre-business only)",
             "conclusion": "success"},
            {"name": "Complete job", "conclusion": "success"},
        ]
        record["jobs"][0]["steps"] = trace
        return record

    def test_attested_database_checkout_git_route_failure_is_once_recoverable(self):
        _, obj, state = self.fixture(job_value=self.database_jobs())
        proof = self.retire(obj)
        self.assertEqual(proof["status"], "prebusiness_recovery_attested")
        self.assertTrue(proof["archived"])
        self.assertEqual(proof["dispatches"], 0)
        self.assertEqual(state[0]["tasks"], [])
        self.assertEqual(state[0]["retiredPrebusinessFailures"][0]["runId"], RUN)
        obj.requester.assert_called_once()

    def test_database_recovery_denies_drift_or_postfailure_business(self):
        cases = {}
        for label, step, conclusion in (
            ("strategy already ran", "Run A-share strategy with retry", "success"),
            ("published ledger", "Publish verified snapshot and ledger to private database", "failure"),
            ("sent mail", "Send A-share mail only after verified ledger publication", "success"),
            ("unknown post failure", "Unexpected business mutation", "success"),
            ("no original database checkout",
             "Windows private database checkout attempt 1 (pre-business only)", "skipped"),
            ("source not verified",
             "Verify bounded Windows Stock source recovery before strategy", "skipped"),
            ("secret unavailable", "Verify private database write token", "failure"),
        ):
            trace = self.database_jobs()
            steps = trace["jobs"][0]["steps"]
            match = [s for s in steps if s["name"] == step]
            if match:
                match[0]["conclusion"] = conclusion
            else:
                steps.insert(-2, {"name": step, "conclusion": conclusion})
            cases[label] = trace
        for label, trace in cases.items():
            with self.subTest(label=label):
                _, obj, memory = self.fixture(job_value=trace)
                with self.assertRaises(RegistryGuard):
                    self.retire(obj)
                obj.requester.assert_not_called()
                self.assertNotIn("retiredPrebusinessFailures", memory[0])

    def test_database_failure_without_named_route_or_repeated_recovery_denied(self):
        unknown = self.database_jobs()
        for step in unknown["jobs"][0]["steps"]:
            if step["name"] == "Refresh verified Git route before Windows win_db retry 2":
                step["name"] = "Unknown failure after checkout"
        _, obj, memory = self.fixture(job_value=unknown)
        with self.assertRaisesRegex(RegistryGuard, "not_known_git_route_failure"):
            self.retire(obj)
        obj.requester.assert_not_called()
        state = data()[1]
        state["retiredPrebusinessFailures"] = deepcopy(state["tasks"])
        _, obj, memory = self.fixture(state=state, job_value=self.database_jobs())
        with self.assertRaisesRegex(RegistryGuard, "once_per_session"):
            self.retire(obj)
        obj.requester.assert_not_called()

    def test_non_hold_does_not_recover(self):
        cfg, state = data()
        state["tasks"][0]["status"] = "verified"
        _, obj, _ = self.fixture(state=state)
        with self.assertRaises(RegistryGuard):
            self.retire(obj)
        obj.requester.assert_not_called()

    def test_coordinator_after_attested_retirement_still_checks_readiness(self):
        cfg, state = data()
        retired = deepcopy(state)
        retired["retiredPrebusinessFailures"] = retired.pop("tasks")
        retired["tasks"] = []
        ports = Mock()
        ports.load.side_effect = [
            (cfg, state, "a"*40), (cfg, retired, "b"*40),
        ]
        ports.retire_prebusiness_hold.return_value = {
            "status": "prebusiness_recovery_attested",
            "archived": True, "dispatches": 0, "businessVerified": False,
        }
        env = {
            "GITHUB_WORKFLOW_REF": "chaonpu/Runner/.github/workflows/production-dispatch.yml@refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_ACTOR": "chaonpu",
            "GITHUB_REF": "refs/heads/main",
        }
        # The test is about one-shot retirement, not the real system date.
        # Pin the wall clock to this synthetic A-share formal trading day.
        with patch.object(c, "ProductionPorts", return_value=ports), \
             patch.object(c, "datetime") as clock, \
             patch.object(c, "prepare", return_value={
                 "alreadyCurrent": True, "readinessRunId": 123,
             }) as ready, \
             patch("sys.stdout"):
            clock.now.return_value = datetime(2026, 10, 26, 9, 0, tzinfo=timezone.utc)
            out = c.execute(env, TASK, DAY, "formal")
        self.assertEqual(out["status"], "skipped")
        ports.retire_prebusiness_hold.assert_called_once_with(TASK, DAY)
        ready.assert_called_once()
        self.assertEqual(ports.load.call_count, 2)


    def us_noeffect_fixture(self):
        cfg, target, memory, failure = self.cloud_fixture()
        row = memory[0]["tasks"][0]
        row.update(id="stock_us:" + DAY, task="stock_us", workflow="run-us.yml",
                   status="hold", runId=RUN)
        failure["jobs"][0]["name"] = f"effect-v1:stock_us:{DAY}:{OWNER}:formal"
        def step(name, result):
            return {"name": name, "conclusion": result}
        failure["jobs"][0]["steps"] = [
            step("Validate optional Runner task identity", "success"),
            step("Verify authoritative database bytes before business changes", "success"),
            step("Admit exact RUNNER task and Stock run binding before coordinated business", "success"),
            step("Check coordinated settled inputs are still current", "success"),
            step("Reconcile verified US ledger projection", "skipped"),
            step("Validate cloud catalog", "success"),
            step("Run US strategy with retry", "failure"),
            step("Show generated result summary", "success"),
            step("Verify approved mobile HTML full report", "skipped"),
            step("Verify private snapshot contract", "skipped"),
            step("Publish verified snapshot and ledger to private database", "skipped"),
            step("Synchronize coordinated inputs to the confirmed settled ledger", "skipped"),
            step("Save successful strategy state", "skipped"),
            step("Save failure-safe caches", "success"),
            step("Verify and attest published ledger receipt", "skipped"),
            step("Send US mail only after verified ledger publication", "skipped"),
            step("Seal postrun-verified US code and rule fingerprint", "skipped"),
            step("Post Checkout theoretical-holdings repository", "success"),
            step("Post Checkout repository", "success"),
            step("Complete job", "success"),
        ]
        proof = run()
        proof["path"] = ".github/workflows/run-us.yml@refs/heads/main"
        target.run.return_value = proof
        coordinator = {
            "id": OWNER, "repository": {"full_name": "chaonpu/Runner"},
            "path": ".github/workflows/stock-us.yml@refs/heads/main",
            "event": "workflow_dispatch", "head_branch": "main",
            "run_attempt": 1, "status": "completed", "conclusion": "failure",
            "inputs": {"execute": True},
        }
        reader = target.private_reader.return_value
        reader.get.side_effect = lambda endpoint: (
            deepcopy(failure) if "/jobs?" in endpoint else
            deepcopy(coordinator) if endpoint.endswith(f"/actions/runs/{OWNER}") else
            {"total_count": 1, "workflow_runs": [deepcopy(proof)]})
        return cfg, target, memory, failure, proof

    def a_noeffect_fixture(self):
        cfg, target, memory, failure = self.cloud_fixture()
        memory[0]["tasks"][0].update(status="hold", runId=RUN)
        target.env.update(
            REQUEST_TASK=TASK, REQUEST_PUBLICATION_MODE="theoretical_catchup",
            GITHUB_REPOSITORY="chaonpu/Runner", GITHUB_REF="refs/heads/main",
            GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_ACTOR="chaonpu",
            GITHUB_WORKFLOW_REF="chaonpu/Runner/.github/workflows/production-dispatch.yml@refs/heads/main",
            GITHUB_SHA="b" * 40, GITHUB_RUN_ID=str(OWNER + 1), GITHUB_RUN_ATTEMPT="1",
        )
        # Before the next close, the previous day is still the native session.
        target.clock = lambda: datetime(2026, 10, 27, 4, tzinfo=timezone.utc)
        job = failure["jobs"][0]
        job.update(head_sha=SHA, head_branch="main", labels=["ubuntu-latest"], run_attempt=1,
                   runner_group_name="GitHub Actions")
        job["steps"] = []

        def add(result, *names):
            for name in names:
                job["steps"].append(dict(name=name, number=len(job["steps"]) + 1,
                                         status="completed", conclusion=result))

        add("success", "Set up job", "Validate optional Runner task identity", "Checkout repository",
            "Verify private database write token", "Checkout theoretical-holdings repository",
            "Restore rebuildable ETF response cache", "Verify authoritative database bytes before business changes",
            "Install coordinator-pinned public calendar snapshot", "Attest calendar snapshot " + "c" * 64,
            "Admit exact RUNNER task and Stock run binding before coordinated business",
            "Check coordinated settled inputs are still current")
        add("skipped", "Reconcile verified A-share ledger projection")
        add("success", "Skip completed A-share session", "Install dependencies")
        add("failure", "Run A-share strategy with retry")
        add("success", "Show generated result summary")
        add("skipped", "Verify approved mobile HTML full report", "Verify private snapshot contract",
            "Publish verified snapshot and ledger to private database",
            "Synchronize coordinated inputs to the confirmed settled ledger",
            "Save successful strategy state")
        add("success", "Save failure-safe caches")
        add("skipped", "Verify and attest published ledger receipt",
            "Send A-share mail only after verified ledger publication",
            "Seal postrun-verified A-share code and rule fingerprint")
        add("success", "Check rebuildable ETF cache directory without hashing quote files",
            "Checkpoint rebuildable ETF response cache", "Post Checkout theoretical-holdings repository",
            "Post Checkout repository", "Complete job")
        coordinator = dict(run(), id=OWNER, path=".github/workflows/production-dispatch.yml",
                           repository={"full_name": "chaonpu/Runner"}, inputs={"execute": True})
        target.private_reader.return_value.get.side_effect = lambda path: (
            deepcopy(failure) if "/jobs?" in path else deepcopy(coordinator)
            if path.endswith(f"/actions/runs/{OWNER}") else
            {"total_count": 1, "workflow_runs": [run()]})
        return cfg, target, memory, job, coordinator

    def test_cloud_a_calculation_failure_archives_exact_run_once_without_dispatch(self):
        cfg, target, memory, job, coordinator = self.a_noeffect_fixture()
        coordinator.pop("inputs")  # REST can omit inputs.
        previous = deepcopy(memory[0]["tasks"][0])
        other = dict(previous, id=TASK + ":2026-10-23", runId=RUN - 1, coordinatorRunId=OWNER - 1)
        memory[0]["tasks"].append(other)
        outcome = target.retire_prebusiness_hold(TASK, DAY)
        self.assertEqual(outcome["status"], "cloud_noeffect_recovery_attested")
        self.assertEqual((outcome["dispatches"], outcome["businessVerified"]), (0, False))
        target.requester.assert_called_once()
        _, method, path, body = target.requester.call_args.args
        self.assertEqual((method, path, body["sha"]),
                         ("PUT", "/repos/chaonpu/Runner/contents/state/tasks.json", "a" * 40))
        self.assertEqual(memory[0]["tasks"], [other])
        self.assertEqual(memory[0]["retiredNoEffectFailures"], [previous])
        # A subsequent run with a new source must keep the original failure intact.
        memory[0]["tasks"].append(dict(previous, sourceSha="f" * 40, coordinatorRunId=OWNER + 2,
                                        runId=RUN + 2, publicationMode="theoretical_catchup"))
        validate(cfg, memory[0])
        target.requester.reset_mock()
        with self.assertRaisesRegex(RegistryGuard, "once_per_session"):
            target.retire_prebusiness_hold(TASK, DAY)
        target.requester.assert_not_called()

    def test_cloud_a_requires_independent_skip_proof_for_every_effect(self):
        _, _, _, job, _ = self.a_noeffect_fixture()
        for name in [s["name"] for s in job["steps"] if s["conclusion"] == "skipped"]:
            for outcome in (None, "success", "cancelled"):
                with self.subTest(name=name, outcome=outcome):
                    _, target, memory, current, _ = self.a_noeffect_fixture()
                    step = next(s for s in current["steps"] if s["name"] == name)
                    if outcome is None:
                        current["steps"].remove(step)
                    else:
                        step["conclusion"] = outcome
                    with self.assertRaises(RegistryGuard):
                        target.retire_prebusiness_hold(TASK, DAY)
                    target.requester.assert_not_called()
                    self.assertEqual(memory[0]["tasks"][0]["status"], "hold")

    def test_cloud_a_rejects_identity_session_or_phase_drift(self):
        for case in ("old_day", "different_market", "new_source", "wrong_workflow",
                     "different_actor", "preview", "same_coordinator", "other_date",
                     "new_attempt", "wrong_job_sha", "other_route", "changed_order",
                     "unknown_pre", "unknown_post", "snapshot", "extra_failure", "open_lease",
                     "missing_prerequisite", "unconfirmed", "conflicting_inputs",
                     "incomplete_trace", "other_calendar", "wrong_group"):
            with self.subTest(case=case):
                cfg, target, memory, job, coordinator = self.a_noeffect_fixture()
                steps = {s["name"]: s for s in job["steps"]}
                if case == "old_day":
                    target.clock = lambda: datetime(2026, 10, 27, 7, tzinfo=timezone.utc)
                elif case == "different_market":
                    target.env["REQUEST_TASK"] = "stock_us"
                elif case == "new_source":
                    target.run.return_value["head_sha"] = "a" * 40
                elif case == "wrong_workflow":
                    coordinator["path"] = ".github/workflows/stock-us.yml"
                elif case == "different_actor":
                    coordinator["actor"]["login"] = "other"
                elif case == "preview":
                    coordinator["inputs"]["execute"] = False
                elif case == "same_coordinator":
                    target.env["GITHUB_RUN_ID"] = str(OWNER)
                elif case == "other_date":
                    coordinator["inputs"]["business_date"] = "2026-10-25"
                elif case == "new_attempt":
                    job["run_attempt"] = 2
                elif case == "wrong_job_sha":
                    job["head_sha"] = "e" * 40
                elif case == "other_route":
                    job["labels"] = ["self-hosted"]
                elif case == "changed_order":
                    steps["Verify private snapshot contract"]["number"] = 1
                elif case == "unknown_pre":
                    steps["Restore rebuildable ETF response cache"]["name"] = "Unknown write"
                elif case == "unknown_post":
                    steps["Checkpoint rebuildable ETF response cache"]["name"] = "Other write"
                elif case == "snapshot":
                    steps["Run A-share strategy with retry"]["conclusion"] = "success"
                    steps["Verify private snapshot contract"]["conclusion"] = "failure"
                elif case == "extra_failure":
                    steps["Save failure-safe caches"]["conclusion"] = "failure"
                elif case == "open_lease":
                    cfg["activeLease"] = {}
                elif case == "missing_prerequisite":
                    steps["Check coordinated settled inputs are still current"]["conclusion"] = "skipped"
                elif case == "unconfirmed":
                    steps["Run A-share strategy with retry"]["status"] = "in_progress"
                elif case == "conflicting_inputs":
                    target.run.return_value["inputs"] = {"force_run": True}
                elif case == "incomplete_trace":
                    job["steps"].pop()
                elif case == "other_calendar":
                    target.run.return_value["inputs"] = dict(
                        force_run=False, task_id=KEY, coordinator_run_id=str(OWNER),
                        runner_mode="ubuntu", calendar_revision="d" * 64)
                elif case == "wrong_group":
                    job["runner_group_name"] = "other"
                with self.assertRaises(RegistryGuard):
                    target.retire_prebusiness_hold(TASK, DAY)
                target.requester.assert_not_called()
                self.assertNotIn("retiredNoEffectFailures", memory[0])

    def test_cloud_a_unconfirmed_archive_never_repeats_put(self):
        _, target, _, _, _ = self.a_noeffect_fixture()
        target.requester.side_effect = None
        target.requester.return_value = {"content": {"sha": "b" * 40}}
        with self.assertRaisesRegex(RegistryGuard, "archive_unconfirmed"):
            target.retire_prebusiness_hold(TASK, DAY)
        target.requester.assert_called_once()

    def retire_us_noeffect(self, target):
        with patch("scheduler.production_ports.context", return_value=OWNER):
            return target.retire_prebusiness_hold("stock_us", DAY)

    def test_cloud_us_failed_calculation_with_all_effects_skipped_archived_once(self):
        cfg, target, memory, _, _ = self.us_noeffect_fixture()
        recovered = self.retire_us_noeffect(target)
        self.assertEqual(recovered["status"], "cloud_noeffect_recovery_attested")
        self.assertEqual(recovered["originalRunId"], RUN)
        self.assertEqual(recovered["dispatches"], 0)
        self.assertEqual(memory[0]["tasks"], [])
        self.assertEqual(memory[0]["retiredNoEffectFailures"][0]["runId"], RUN)
        validate(cfg, memory[0])
        target.requester.assert_called_once()

        # Reintroducing the same day after a failed second attempt must not
        # retire it again, even if the new run differs.
        old = deepcopy(memory[0]["retiredNoEffectFailures"][0])
        new = deepcopy(old)
        new.update(runId=RUN + 1, coordinatorRunId=OWNER + 1)
        memory[0]["tasks"].append(new)
        target.requester.reset_mock()
        with self.assertRaisesRegex(RegistryGuard, "once_per_session"):
            self.retire_us_noeffect(target)
        target.requester.assert_not_called()

    def us_snapshot_noeffect_fixture(self):
        cfg, target, memory, failure, proof = self.us_noeffect_fixture()
        phases = {
            "Run US strategy with retry": "success",
            "Verify approved mobile HTML full report": "success",
            "Verify private snapshot contract": "failure",
            "Save failure-safe caches": "skipped",
        }
        for step in failure["jobs"][0]["steps"]:
            if step["name"] in phases:
                step["conclusion"] = phases[step["name"]]
        return cfg, target, memory, failure, proof

    def test_cloud_us_failed_snapshot_contract_before_publication_archived_once(self):
        cfg, target, memory, _, _ = self.us_snapshot_noeffect_fixture()
        recovered = self.retire_us_noeffect(target)
        self.assertEqual(recovered["status"], "cloud_noeffect_recovery_attested")
        self.assertEqual(recovered["originalRunId"], RUN)
        self.assertEqual(recovered["dispatches"], 0)
        self.assertEqual(memory[0]["tasks"], [])
        self.assertEqual(memory[0]["retiredNoEffectFailures"][0]["runId"], RUN)
        validate(cfg, memory[0])
        target.requester.assert_called_once()
        old = deepcopy(memory[0]["retiredNoEffectFailures"][0])
        memory[0]["tasks"].append(dict(old, runId=RUN + 1, coordinatorRunId=OWNER + 1))
        target.requester.reset_mock()
        with self.assertRaisesRegex(RegistryGuard, "once_per_session"):
            self.retire_us_noeffect(target)
        target.requester.assert_not_called()

    def test_cloud_us_snapshot_recovery_rejects_unverified_phases(self):
        for name, status in (
            ("Run US strategy with retry", "skipped"),
            ("Verify approved mobile HTML full report", "skipped"),
            ("Verify private snapshot contract", "success"),
            ("Reconcile verified US ledger projection", "success"),
            ("Publish verified snapshot and ledger to private database", "success"),
            ("Synchronize coordinated inputs to the confirmed settled ledger", "success"),
            ("Save successful strategy state", "success"),
            ("Verify and attest published ledger receipt", "success"),
            ("Send US mail only after verified ledger publication", "success"),
            ("Seal postrun-verified US code and rule fingerprint", "success"),
        ):
            with self.subTest(name=name):
                _, target, memory, failure, _ = self.us_snapshot_noeffect_fixture()
                next(x for x in failure["jobs"][0]["steps"]
                     if x["name"] == name)["conclusion"] = status
                with self.assertRaises(RegistryGuard):
                    self.retire_us_noeffect(target)
                target.requester.assert_not_called()
                self.assertEqual(memory[0]["tasks"][0]["status"], "hold")

    def test_cloud_us_snapshot_recovery_rejects_reordered_or_unknown_effect(self):
        for variant in ("reordered_publication", "unknown_postwork", "missing_mail"):
            with self.subTest(variant=variant):
                _, target, memory, failure, _ = self.us_snapshot_noeffect_fixture()
                steps = failure["jobs"][0]["steps"]
                if variant == "reordered_publication":
                    idx = next(i for i, x in enumerate(steps)
                               if x["name"] == "Publish verified snapshot and ledger to private database")
                    steps.insert(0, steps.pop(idx))
                elif variant == "unknown_postwork":
                    steps.insert(-1, {"name": "Unknown mutation", "conclusion": "success"})
                else:
                    steps[:] = [x for x in steps
                                if x["name"] != "Send US mail only after verified ledger publication"]
                with self.assertRaises(RegistryGuard):
                    self.retire_us_noeffect(target)
                target.requester.assert_not_called()
                self.assertEqual(memory[0]["tasks"][0]["status"], "hold")

    def test_cloud_us_noeffect_requires_every_publication_step_skipped(self):
        for name in (
            "Publish verified snapshot and ledger to private database",
            "Synchronize coordinated inputs to the confirmed settled ledger",
            "Save successful strategy state",
            "Verify and attest published ledger receipt",
            "Send US mail only after verified ledger publication",
        ):
            with self.subTest(name=name):
                _, target, memory, failure, _ = self.us_noeffect_fixture()
                for step in failure["jobs"][0]["steps"]:
                    if step["name"] == name:
                        step["conclusion"] = "success"
                with self.assertRaisesRegex(RegistryGuard, "publication_not_skipped"):
                    self.retire_us_noeffect(target)
                target.requester.assert_not_called()
                self.assertEqual(memory[0]["tasks"][0]["status"], "hold")
                self.assertNotIn("retiredNoEffectFailures", memory[0])

    def test_cloud_us_noeffect_rejects_extra_business_and_identity_drift(self):
        for variant in ("unknown_postwork", "second_failure", "missing_preflight",
                        "wrong_source", "wrong_original_run"):
            with self.subTest(variant=variant):
                _, target, _, failure, proof = self.us_noeffect_fixture()
                steps = failure["jobs"][0]["steps"]
                if variant == "unknown_postwork":
                    steps.insert(-1, {"name": "Post unknown mutation", "conclusion": "success"})
                elif variant == "second_failure":
                    steps.insert(-1, {"name": "Other business", "conclusion": "failure"})
                elif variant == "missing_preflight":
                    next(x for x in steps if x["name"] == "Validate cloud catalog")["conclusion"] = "skipped"
                elif variant == "wrong_source":
                    proof["head_sha"] = "a" * 40
                    target.run.return_value = proof
                else:
                    target.run.return_value = {**proof, "id": RUN + 1}
                with self.assertRaises(RegistryGuard):
                    self.retire_us_noeffect(target)
                target.requester.assert_not_called()


if __name__ == "__main__":
    unittest.main()

