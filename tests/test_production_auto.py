"""Automatic date/mode boundaries and preview/execute parity."""
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch
import unittest

from scheduler import production_coordinator as c
from scheduler import calendar_runtime as runtime
from scheduler.production_registry import RegistryGuard
from test_production_session import environment


def utc(month, day, hour, minute=0):
    return datetime(2026, month, day, hour, minute, tzinfo=timezone.utc)


class AutomaticStrategyTests(unittest.TestCase):
    def test_cloud_only_stops_before_readiness_even_with_idle_windows(self):
        for task in ("stock_a", "stock_us"):
            for capacity in ("insufficient", "exhausted", "unknown"):
                ports = Mock()
                ports.env = {"STOCK_CLOUD_ONLY": "true"}
                cfg = {"tasks": {task: {}}, "accounts": {"chaonpu": {}}}
                with self.subTest(task=task, capacity=capacity), \
                     patch.object(c, "existing_attempt", return_value={"status":"no_active_run"}), \
                     patch.object(c, "hosted_capacity", return_value=capacity), \
                     patch.object(c, "runner_for_repo") as runner, \
                     self.assertRaisesRegex(RegistryGuard, "cloud_only_route_unavailable"):
                    c.prepare(ports, cfg, task, "2026-10-19", "theoretical_catchup", {"tasks":[]})
                runner.assert_not_called()
                ports.requester.assert_not_called()

    def test_cloud_only_preserves_prior_hold_if_billing_unverified(self):
        env = dict(environment(), STOCK_CLOUD_ONLY="true")
        with patch.object(c, "ProductionPorts") as cls, \
             patch.object(c, "hosted_capacity", return_value="unknown"):
            ports = cls.return_value
            ports.load.return_value = ({"accounts":{"chaonpu":{}}, "tasks":{"stock_a":{}}},
                                       {"tasks":[{"id":"stock_a:2026-12-25","status":"hold"}]}, "a"*40)
            with self.assertRaisesRegex(RegistryGuard, "cloud_only_route_unavailable"):
                c.execute(env, "stock_a", "2026-12-25", "theoretical_catchup")
            ports.retire_prebusiness_hold.assert_not_called()
            ports.requester.assert_not_called()

    def test_both_market_readiness_dispatches_request_auto_with_own_verified_source(self):
        for task, workflow in (("stock_a", "production-readiness-cloud-a.yml"),
                               ("stock_us", "production-readiness-cloud-us.yml")):
            with self.subTest(task=task):
                ports = Mock()
                ports.env = {"CHAONPU_ACTIONS_READ_TOKEN": "synthetic"}
                ports.requester.return_value = {"workflow_run_id": 90000000001}
                visible = {"event": "workflow_dispatch", "head_branch": "main",
                    "run_attempt": 1, "path": ".github/workflows/" + workflow,
                    "status": "completed", "conclusion": "success", "head_sha": "b" * 40}
                ports.run.side_effect = [RegistryGuard("private_actions_read_not_found"), visible]
                cfg = {"tasks": {task: {}}, "accounts": {"chaonpu": {}}}
                state = {"tasks": [
                    {"task": task, "status": "verified", "id": task + ":2026-10-16", "sourceSha": "a" * 40},
                    {"task": task, "status": "hold", "id": task + ":2026-10-18", "sourceSha": "c" * 40},
                ]}
                with patch.object(c, "existing_attempt", return_value={"status": "no_active_run"}), \
                     patch.object(c, "hosted_capacity", return_value="available"), \
                     patch.object(c, "inspect", return_value={"marketDataReady": True, "sourceSha": "b" * 40}), \
                     patch.object(c.time, "sleep") as sleep, \
                     patch("sys.stdout", new_callable=io.StringIO):
                    c.prepare(ports, cfg, task, "2026-10-19", "formal", state)
                self.assertEqual(ports.run.call_count, 2)
                self.assertEqual(sleep.call_count, 1)
                sleep.assert_called_once_with(2)
                ports.requester.assert_called_once()
                inputs = ports.requester.call_args.args[3]["inputs"]
                self.assertEqual(inputs["readiness_profile"], "auto")
                self.assertEqual(inputs["previous_verified_sha"], "a" * 40)

    def test_delayed_step_metadata_never_repeats_dispatch_or_extends_freshness(self):
        rid = 90000000001
        sha = "b" * 40
        pending = {"evidenceStatus": "hold_evidence_steps_pending", "marketDataReady": False, "sourceSha": ""}
        fresh = {"evidenceStatus": "private_readiness_run_and_dated_job_match", "marketDataReady": True, "sourceSha": sha}
        stale = {"evidenceStatus": "hold_evidence_stale_or_future", "marketDataReady": False, "sourceSha": ""}
        for results, waits, passes in (([pending, fresh], 1, True), ([pending, stale], 1, False),
                                       ([pending] * 31, 30, False)):
            with self.subTest(waits=waits, passes=passes):
                ports = Mock()
                ports.env = {"CHAONPU_ACTIONS_READ_TOKEN": "synthetic"}
                ports.requester.return_value = {"workflow_run_id": rid}
                ports.run.return_value = {"event": "workflow_dispatch", "head_branch": "main", "run_attempt": 1,
                    "path": ".github/workflows/production-readiness-cloud-us.yml",
                    "status": "completed", "conclusion": "success", "head_sha": sha}
                cfg = {"tasks": {"stock_us": {}}, "accounts": {"chaonpu": {}}}
                with patch.object(c, "existing_attempt", return_value={"status": "no_active_run"}), \
                     patch.object(c, "hosted_capacity", return_value="available"), \
                     patch.object(c, "inspect", side_effect=results) as inspect, \
                     patch.object(c.time, "sleep") as sleep, patch("sys.stdout", new_callable=io.StringIO):
                    if passes:
                        self.assertEqual(c.prepare(ports, cfg, "stock_us", "2026-10-19", "formal", {"tasks": []})["readinessRunId"], rid)
                    else:
                        with self.assertRaisesRegex(RegistryGuard, "fresh_private_readiness_not_verified"):
                            c.prepare(ports, cfg, "stock_us", "2026-10-19", "formal", {"tasks": []})
                ports.requester.assert_called_once()
                self.assertEqual(sleep.call_count, waits)
                self.assertTrue(all(call.kwargs["expected_run_id"] == rid for call in inspect.call_args_list))

    def test_acknowledged_readiness_id_has_bounded_404_visibility_grace(self):
        for task in ("stock_a", "stock_us"):
            with self.subTest(task=task):
                ports = Mock()
                ports.env = {"CHAONPU_ACTIONS_READ_TOKEN": "synthetic"}
                ports.requester.return_value = {"workflow_run_id": 90000000001}
                ports.run.side_effect = RegistryGuard("private_actions_read_not_found")
                cfg = {"tasks": {task: {}}, "accounts": {"chaonpu": {}}}
                with patch.object(c, "existing_attempt", return_value={"status": "no_active_run"}), \
                     patch.object(c, "hosted_capacity", return_value="available"), \
                     patch.object(c.time, "sleep") as sleep, \
                     patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaisesRegex(RegistryGuard, "private_actions_read_not_found"):
                        c.prepare(ports, cfg, task, "2026-10-19", "formal", {"tasks": []})
                self.assertEqual(ports.run.call_count, 15)
                self.assertTrue(all(call.args == ("chaonpu/Stock", 90000000001)
                                    for call in ports.run.call_args_list))
                self.assertEqual(sleep.call_count, 14)
                ports.requester.assert_called_once()

    def test_non_404_readiness_failure_is_never_retried(self):
        ports = Mock()
        ports.env = {"CHAONPU_ACTIONS_READ_TOKEN": "synthetic"}
        ports.requester.return_value = {"workflow_run_id": 90000000001}
        ports.run.side_effect = RegistryGuard("private_actions_read_permission_denied")
        cfg = {"tasks": {"stock_a": {}}, "accounts": {"chaonpu": {}}}
        with patch.object(c, "existing_attempt", return_value={"status": "no_active_run"}), \
             patch.object(c, "hosted_capacity", return_value="available"), \
             patch.object(c.time, "sleep") as sleep, \
             patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaisesRegex(RegistryGuard, "private_actions_read_permission_denied"):
                c.prepare(ports, cfg, "stock_a", "2026-10-19", "formal", {"tasks": []})
        ports.run.assert_called_once_with("chaonpu/Stock", 90000000001)
        sleep.assert_not_called()
        ports.requester.assert_called_once()

    def test_unacknowledged_readiness_dispatch_is_not_queried_or_repeated(self):
        ports = Mock()
        ports.env = {"CHAONPU_ACTIONS_READ_TOKEN": "synthetic"}
        ports.requester.return_value = {}
        cfg = {"tasks": {"stock_a": {}}, "accounts": {"chaonpu": {}}}
        with patch.object(c, "existing_attempt", return_value={"status": "no_active_run"}), \
             patch.object(c, "hosted_capacity", return_value="available"), \
             patch.object(c.time, "sleep") as sleep:
            with self.assertRaisesRegex(RegistryGuard, "readiness_dispatch_unknown_do_not_repeat"):
                c.prepare(ports, cfg, "stock_a", "2026-10-19", "formal", {"tasks": []})
        ports.requester.assert_called_once()
        ports.run.assert_not_called()
        sleep.assert_not_called()

    def test_a_close_boundary(self):
        before=c.resolve_request('stock_a',now=utc(10,19,6,59))
        after=c.resolve_request('stock_a',now=utc(10,19,7))
        self.assertEqual((before['businessDate'],before['publicationMode']),('2026-10-16','theoretical_catchup'))
        self.assertEqual((after['businessDate'],after['publicationMode']),('2026-10-19','formal'))

    def test_us_china_next_morning_is_still_formal(self):
        plan=c.resolve_request('stock_us',now=utc(10,16,22))
        self.assertEqual((plan['businessDate'],plan['publicationMode']),('2026-10-16','formal'))
        self.assertEqual(plan['marketTimezone'],'America/New_York')

    def test_us_native_midnight_switches_to_catchup(self):
        before=c.resolve_request('stock_us',now=utc(10,17,3,59))
        after=c.resolve_request('stock_us',now=utc(10,17,4))
        self.assertEqual(before['publicationMode'],'formal')
        self.assertEqual(after['publicationMode'],'theoretical_catchup')
        self.assertEqual(after['businessDate'],'2026-10-16')

    def test_holiday_and_early_close(self):
        china=c.resolve_request('stock_a',now=utc(10,7,8))
        us=c.resolve_request('stock_us',now=utc(11,27,18))
        self.assertEqual((china['businessDate'],china['publicationMode']),('2026-09-30','theoretical_catchup'))
        self.assertEqual((us['businessDate'],us['publicationMode']),('2026-11-27','formal'))

    def test_bundled_rollover_offline_and_first_close_in_each_market(self):
        offline = Mock(side_effect=OSError("offline"))
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True), \
                patch.object(runtime, "_snapshot", None):
            cache = Path(folder) / "calendar.json"
            pinned = runtime.pin_latest(cache, fetch=offline)
            self.assertEqual(pinned["calendarOrigin"], "bundled")
            self.assertEqual(cache.read_bytes(), runtime.seed_path().read_bytes())
            for task, hour in (("stock_a", 7), ("stock_us", 21)):
                for day, hh, mm, expected, mode in (
                    (1, 9, 0, "2026-12-31", "theoretical_catchup"),
                    (4, hour - 1, 59, "2026-12-31", "theoretical_catchup"),
                    (4, hour, 0, "2027-01-04", "formal"),
                ):
                    with self.subTest(task=task, day=day, hour=hh):
                        now = datetime(2027, 1, day, hh, mm, tzinfo=timezone.utc)
                        plan = c.resolve_request(task, now=now)
                        self.assertEqual((plan["businessDate"], plan["publicationMode"]), (expected, mode))
                        self.assertEqual(plan["calendarRevision"], pinned["calendarRevision"])
                        if mode == "theoretical_catchup":
                            with self.assertRaisesRegex(RegistryGuard, "publication_window"):
                                c.resolve_request(task, mode="formal", now=now)
            with self.assertRaisesRegex(runtime.CalendarUnavailable, "requested_revision_unavailable"):
                runtime.pin_latest(cache, revision="0" * 64, fetch=offline)

    def test_calendar_exhaustion_cannot_dispatch(self):
        for task, market in (("stock_a", "CN_EQ"), ("stock_us", "US_EQ")):
            years = runtime.current()["data"]["calendars"][market]["years"]
            unknown = max(map(int, years)) + 1
            with self.subTest(task=task), self.assertRaisesRegex(RegistryGuard, "business_date_unavailable"):
                c.resolve_request(task, now=datetime(unknown, 1, 5, 22, tzinfo=timezone.utc))

    def test_internal_override_cannot_replay_historical_universe(self):
        with self.assertRaisesRegex(RegistryGuard,'historical_decision_replay_unsupported'):
            c.resolve_request('stock_us','2026-10-15',now=utc(10,17,17))
        with self.assertRaisesRegex(RegistryGuard,'publication_window'):
            c.resolve_request('stock_us',mode='formal',now=utc(10,17,17))

    def test_manual_workflows_expose_only_execute_and_optional_cloud_restriction(self):
        from pathlib import Path
        import re
        root=Path(__file__).resolve().parents[1]
        for name in ('production-dispatch.yml','stock-us.yml'):
            text=(root/'.github/workflows'/name).read_text()
            trigger=text.split('on:\n',1)[1].split('\npermissions:',1)[0]
            self.assertEqual(re.findall(r'^  (\w+):',trigger,re.M),['workflow_dispatch'])
            self.assertEqual(re.findall(r'^      (\w+):',trigger,re.M),['execute','cloud_only'])
            self.assertEqual(trigger.count("type: boolean"), 2)
            self.assertEqual(trigger.count("default: false"), 2)
            self.assertIn('STOCK_CLOUD_ONLY: ${{ inputs.cloud_only }}', text)
            self.assertIn('args=(--task "$TASK")',text)
            self.assertNotIn('inputs.business_date',text)
            self.assertNotIn('inputs.publication_mode',text)

    def run_cli(self, execute):
        plan={'businessDate':'2026-10-16','publicationMode':'theoretical_catchup',
              'dateMode':'auto_official_schedule_candidate','marketTimezone':'America/New_York'}
        env=dict(environment(),GITHUB_WORKFLOW_REF='chaonpu/Runner/.github/workflows/stock-us.yml@refs/heads/main')
        ports=Mock()
        ports.load.return_value=({'tasks':{'stock_us':{'publicationMode':'formal'}}},{'tasks':[]},'blob')
        argv=['coordinator','--task','stock_us']+(['--execute'] if execute else [])
        with patch.dict(c.os.environ,env,clear=True),patch('sys.argv',argv),\
             patch.object(c,'pin_latest'),patch.object(c,'resolve_request',return_value=plan) as resolve,\
             patch.object(c,'execute') as run,patch.object(c,'ReadOnlyPorts',return_value=ports),\
             patch('scheduler.production_ports.public_report',return_value={'dispatchAuthorized':False}),\
             patch('sys.stdout',new_callable=io.StringIO) as output:
            self.assertEqual(c.main(),0)
            resolve.assert_called_once_with('stock_us','','auto')
            if execute:
                run.assert_called_once()
                self.assertEqual(run.call_args.args[1:],('stock_us','2026-10-16','theoretical_catchup'))
                ports.load.assert_not_called()
            else:
                run.assert_not_called()
                cfg,_,task,day=ports.audit.call_args.args
                self.assertEqual(cfg['tasks'][task]['publicationMode'],'theoretical_catchup')
                self.assertEqual(day,'2026-10-16')
                report=json.loads(output.getvalue().splitlines()[-1])
                self.assertEqual(report['publicationMode'],'theoretical_catchup')
                self.assertFalse(report['dispatchAuthorized'])

    def test_preview_uses_automatic_mode_without_execution(self):
        self.run_cli(False)

    def test_execution_uses_same_resolved_plan(self):
        self.run_cli(True)

