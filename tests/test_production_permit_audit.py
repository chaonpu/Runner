"""Race the read-only inspection against the real permit protocol in memory."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import unittest
from unittest.mock import Mock, patch

from scheduler import permit_audit
from scheduler.production_lease import Lease
from scheduler.production_ports import PUBLIC, ReadOnlyPorts
from scheduler.production_registry import RegistryGuard, bind_run, reserve
from test_production_completion import LifecycleBackend
from test_production_session import DAY, OWNER, SOURCE, TARGET, environment
from tests.production_fixtures import idle_config, idle_registry

NOW = datetime(2026, 10, 16, 21, tzinfo=timezone.utc)


class PermitAuditTests(unittest.TestCase):
    def setUp(self):
        self.backend = LifecycleBackend()
        self.ports = ReadOnlyPorts(dict(environment(), GH_TOKEN="fake"), requester=self.backend.request)
        self.read = Mock()
        self.sleep = Mock()

    def arm(self, task="stock_a", mode="formal", route="cloud", *, register=True):
        path = ".github/workflows/" + ("stock-us.yml" if task == "stock_us" else "production-dispatch.yml")
        self.ports.env["GITHUB_WORKFLOW_REF"] = "chaonpu/Runner/" + path + "@refs/heads/main"
        self.read.return_value = {
            "id": OWNER, "actor": {"login": "chaonpu"}, "event": "workflow_dispatch",
            "repository": {"full_name": "chaonpu/Runner"}, "head_branch": "main",
            "path": path, "run_attempt": 1, "status": "in_progress", "conclusion": None,
        }
        self.backend.config, self.backend.state = idle_config(), idle_registry()
        lease = Lease(self.ports)
        with patch("scheduler.production_lease.datetime") as clock:
            clock.now.return_value = NOW
            lease.arm(task, DAY, mode)
        if register:
            self.backend.state = reserve(
                self.backend.config, self.backend.state, task, business_date=DAY,
                coordinator_run_id=OWNER, route=route, at=NOW.isoformat(),
                source_sha=SOURCE, publication_mode=mode)
        self.backend.calls.clear()
        return lease

    def audit(self, now=NOW):
        return permit_audit.audit(self.ports, self.read, clock=lambda: now, sleep=self.sleep)

    def test_idle_requires_every_switch_closed_and_valid_registry(self):
        self.backend.state = idle_registry()
        self.assertEqual(self.audit(), {"status": "closed"})
        for task in ("stock_a", "stock_us", "android"):
            self.backend.config = idle_config()
            self.backend.config["tasks"][task]["enabledForDispatch"] = True
            with self.assertRaisesRegex(RegistryGuard, "task_switch"):
                self.audit()
        for change in ({"dispatchEnabled": True}, {"dispatchEnabled": 0}, {"activeLease": None}):
            self.backend.config = dict(idle_config(), **change)
            with self.assertRaises(RegistryGuard):
                self.audit()
        self.backend.config = idle_config()
        self.backend.state["tasks"][0]["privateData"] = "invalid"
        with self.assertRaisesRegex(RegistryGuard, "invalid_public_task_fields"):
            self.audit()
        self.read.assert_not_called()

    def test_both_markets_before_during_and_after_execution(self):
        for task in ("stock_a", "stock_us"):
            for mode in ("formal", "theoretical_catchup"):
                for route in ("cloud", "windows"):
                    with self.subTest(task=task, mode=mode, route=route):
                        lease = self.arm(task, mode, route)
                        key = task + ":" + DAY
                        self.assertEqual(self.audit()["status"], "active")
                        self.backend.state = bind_run(self.backend.config, self.backend.state,
                                                      key, run_id=TARGET, at=NOW.isoformat())
                        for status in ("dispatched", "running", "awaiting_effect_verification",
                                       "hold", "verified"):
                            self.backend.state["tasks"][-1]["status"] = status
                            before = deepcopy((self.backend.config, self.backend.state))
                            result = self.audit(NOW + timedelta(minutes=24))
                            self.assertEqual(result, {"status": "active", "taskId": key,
                                                      "coordinatorRunId": OWNER})
                            self.assertEqual(before, (self.backend.config, self.backend.state))
                        self.assertTrue(all(m == "GET" and p.startswith(PUBLIC + "/")
                                            for m, p in self.backend.calls))
                        self.read.assert_called_with(PUBLIC + "/actions/runs/" + str(OWNER))
                        self.assertEqual(idle_config()["dispatchEnabled"], False)
                        lease.release()
                        self.assertEqual(self.audit()["status"], "closed")

    def test_only_brief_verified_pre_registration_gap_allowed(self):
        self.arm(register=False)
        self.assertEqual(self.audit(NOW + timedelta(seconds=20))["status"], "registering")
        self.read.assert_called_once()
        with self.assertRaisesRegex(RegistryGuard, "registration_missing"):
            self.audit(NOW + timedelta(minutes=5))

    def test_expired_malformed_or_inconsistent_permit_fails_closed(self):
        for change in ({"expiresAt": NOW.isoformat()}, {"expiresAt": "2026-10-16T22:00:00"},
                       {"expiresAt": (NOW + timedelta(hours=7)).isoformat()},
                       {"coordinatorRunId": True}, {"taskId": "stock_a:2026-02-30"},
                       {"taskId": "android:" + SOURCE}, {"publicationMode": "other"},
                       {"restoreTask": {}}, {"unexpected": True}):
            self.arm()
            self.backend.config["activeLease"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.audit()
        self.read.assert_not_called()

    def test_wrong_task_switch_or_route_or_registry_binding(self):
        for name, change in (("stock_us", {"enabledForDispatch": True}),
                             ("android", {"enabledForDispatch": True}),
                             ("stock_a", {"enabledForDispatch": False}),
                             ("stock_a", {"windowsWorkflow": None}),
                             ("stock_a", {"publicationMode": "theoretical_catchup"})):
            self.arm()
            self.backend.config["tasks"][name].update(change)
            with self.assertRaises(RegistryGuard):
                self.audit()
        for change in ({"id": "stock_a:2026-10-15"}, {"coordinatorRunId": OWNER + 1},
                       {"publicationMode": "theoretical_catchup"}, {"sourceSha": "invalid"}):
            self.arm()
            self.backend.state["tasks"][-1].update(change)
            with self.assertRaises(RegistryGuard):
                self.audit()
        self.read.assert_not_called()

    def test_only_exact_first_manual_run_by_owner_allowed(self):
        for key, value in (("id", OWNER + 1), ("repository", {"full_name": "chaonpu/Stock"}),
                           ("event", "push"), ("actor", {"login": "other"}), ("head_branch", "dev"),
                           ("path", ".github/workflows/stock-us.yml"), ("run_attempt", 2),
                           ("run_attempt", True), ("inputs", {"execute": "false"})):
            self.arm()
            self.read.return_value[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(RegistryGuard, "permit_owner"):
                self.audit()

    def test_coordinator_finished_during_read_reloads_latest_pair(self):
        lease = self.arm()
        def finish(path):
            lease.release()
            return dict(self.read.return_value, status="completed", conclusion="success")
        self.read.side_effect = finish
        self.assertEqual(self.audit(), {"status": "closed"})
        self.sleep.assert_called_once_with(2)

    def test_inactive_owner_with_residual_permit_never_unlocks(self):
        self.arm()
        self.read.return_value.update(status="completed", conclusion="success")
        with self.assertRaisesRegex(RegistryGuard, "permit_owner_inactive"):
            self.audit()
        self.assertEqual(self.read.call_count, 3)
        self.assertTrue(all(method == "GET" for method, _ in self.backend.calls))
        self.assertIn("activeLease", self.backend.config)

    def test_unavailable_metadata_fails_without_leaking_response(self):
        self.arm()
        with patch.object(permit_audit, "ReadOnlyPorts", return_value=self.ports), \
             patch.object(permit_audit.GitHubReadOnly, "get", side_effect=OSError("sensitive")), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertNotEqual(permit_audit.main(), 0)
            self.assertNotIn("sensitive", output.getvalue())
