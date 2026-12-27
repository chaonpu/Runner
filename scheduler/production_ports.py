"""Restricted GitHub adapters; the ONLY CLI constructs ReadOnlyPorts.

ProductionPorts is not wired to any workflow. Its writes require the exact
original production context, enabled live configuration, confirmed reservation
and fresh private readiness evidence. No retry, cancellation or private files.
"""
from __future__ import annotations

import argparse
import base64
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time
import urllib.request
from urllib.parse import quote

from scheduler.exchange_schedule import evaluate
from scheduler.production_evidence import inspect, WORKFLOWS as READY_WINDOWS, CLOUD_WORKFLOWS
from scheduler.policies import hosted_capacity
from scheduler.production_registry import RegistryGuard, validate, observe_run
from scheduler.production_session import cloud_only, context, dispatch_inputs, readiness, confirm_persisted_state, WORKFLOWS, WORKFLOW_REF, SHA, RUN_ID
from scheduler.production_store import save as registry_save, verify_change
from scheduler.probes import GitHubReadOnly, account_usage, runner_for_repo, existing_attempt, retryable_get_error, safe_error

PUBLIC = "/repos/chaonpu/Runner"
PRIVATE = "/repos/chaonpu/Stock"
CONFIG = "config/repositories.json"
REGISTRY = "state/tasks.json"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bounded_open(req, timeout):
    # A fixed-repository request must not forward credentials or a write body
    # to a renamed repository, different endpoint or external host.
    return urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout)


def need(ok, code):
    if not ok:
        raise RegistryGuard(code)


def request(token, method, path, body=None, *, opener=bounded_open):
    """One request only, with an endpoint/method allowlist before credentials."""
    public_get = path == PUBLIC + "/branches/main" or bool(re.fullmatch(
        re.escape(PUBLIC) + r"/contents/(config/repositories\.json|config/launch-request\.json|state/tasks\.json)\?ref=[0-9a-f]{40}", path))
    public_put = path in (PUBLIC + "/contents/" + REGISTRY, PUBLIC + "/contents/" + CONFIG)
    private_post = path in {PRIVATE + "/actions/workflows/" + wf + "/dispatches"
                            for wf in (*WORKFLOWS.values(), *READY_WINDOWS.values(), *CLOUD_WORKFLOWS.values())}
    public_launch = path == PUBLIC + "/actions/workflows/production-dispatch.yml/dispatches"
    need((method == "GET" and public_get and body is None)
         or (method == "PUT" and public_put and isinstance(body, dict))
         or (method == "POST" and (private_post or public_launch) and isinstance(body, dict)),
         "ports_endpoint_not_allowed")
    need(isinstance(token, str) and bool(token), "ports_credential_missing")
    req = urllib.request.Request("https://api.github.com" + path, method=method,
        data=None if body is None else json.dumps(body, separators=(",", ":")).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10",
                 "Content-Type": "application/json", "User-Agent": "ziwuxilv-production-ports/1.0"})
    try:
        for attempt in range(2 if method == "GET" else 1):
            try:
                with opener(req, timeout=20) as response:
                    raw = response.read(2_000_001)
                need(len(raw) <= 2_000_000, "ports_response_oversized")
                value = json.loads(raw) if raw else {}
                need(isinstance(value, dict), "ports_response_invalid")
                return value
            except Exception as exc:
                if method != "GET" or attempt or not retryable_get_error(exc):
                    raise
                time.sleep(0.35)
    except Exception:
        raise RegistryGuard("ports_response_uncertain_no_retry") from None


def document(record, path):
    need(isinstance(record, dict) and record.get("type") == "file"
         and record.get("path") == path and record.get("encoding") == "base64"
         and bool(SHA.fullmatch(str(record.get("sha", ""))))
         and isinstance(record.get("content"), str) and len(record["content"]) <= 2_000_000,
         "ports_public_document_invalid")
    try:
        raw = base64.b64decode(record["content"].replace("\r", "").replace("\n", ""), validate=True)
        digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        need(digest == record["sha"], "ports_public_blob_mismatch")
        data = json.loads(raw)
        need(isinstance(data, dict), "ports_public_json_invalid")
        return data, record["sha"]
    except (ValueError, UnicodeError, TypeError):
        raise RegistryGuard("ports_public_document_invalid") from None


class ReadOnlyPorts:
    def __init__(self, env, *, requester=request, reader_factory=GitHubReadOnly,
                 bill=account_usage, runner=runner_for_repo, active=existing_attempt,
                 clock=lambda: datetime.now(timezone.utc)):
        self.env, self.requester, self.reader_factory = deepcopy(dict(env)), requester, reader_factory
        self.bill, self.runner, self.active, self.clock = bill, runner, active, clock
        self._audits = {}

    def load(self):
        token = self.env.get("GH_TOKEN", "")
        branch = self.requester(token, "GET", PUBLIC + "/branches/main")
        sha = branch.get("commit", {}).get("sha")
        need(bool(SHA.fullmatch(str(sha))), "ports_public_head_invalid")
        cfg, _ = document(self.requester(token, "GET", PUBLIC + "/contents/" + CONFIG + "?ref=" + sha), CONFIG)
        state, blob = document(self.requester(token, "GET", PUBLIC + "/contents/" + REGISTRY + "?ref=" + sha), REGISTRY)
        need(cfg.get("version") == 1 and isinstance(cfg.get("accounts"), dict), "ports_config_invalid")
        account = cfg["accounts"].get("chaonpu", {})
        need(account.get("actionsSecret") == "CHAONPU_ACTIONS_READ_TOKEN"
             and account.get("billingSecret") == "CHAONPU_BILLING_READ_TOKEN"
             and account.get("runnerSecret") == "RUNNER_READ_TOKEN", "ports_credential_mapping_invalid")
        validate(cfg, state)
        return cfg, state, blob

    def private_reader(self):
        return self.reader_factory(self.env.get("CHAONPU_ACTIONS_READ_TOKEN", ""))

    def run(self, repo, rid):
        need(repo == "chaonpu/Stock" and type(rid) is int and RUN_ID.fullmatch(str(rid)),
             "ports_run_target_invalid")
        # GitHub may return the exact Run ID in dispatch acknowledgement before
        # GET /actions/runs/<id> becomes visible. Only the in-process ID returned
        # by our ONE accepted POST is eligible for bounded 404 readback polling.
        # No additional POST/PUT and no fallback to an unrelated run are allowed.
        just_dispatched = any(
            x.get("runId") == rid for x in getattr(self, "_accepted", {}).values())
        attempts = 15 if just_dispatched else 1
        for index in range(attempts):
            try:
                result = self.private_reader().get(PRIVATE + f"/actions/runs/{rid}")
            except (OSError, ValueError) as exc:
                if (just_dispatched and safe_error(exc) == "not_found"
                        and index + 1 < attempts):
                    time.sleep(2)
                    continue
                raise RegistryGuard("private_actions_read_" + safe_error(exc)) from None
            need(isinstance(result, dict) and type(result.get("id")) is int and result["id"] == rid
                 and result.get("repository", {}).get("full_name") == repo,
                 "ports_run_response_invalid")
            return result
        raise RegistryGuard("private_actions_read_not_found")

    def audit(self, config, state, task, day):
        need(task in WORKFLOWS and isinstance(config, dict), "ports_task_not_allowed")
        spec = config.get("tasks", {}).get(task, {})
        need(spec.get("repo") == "chaonpu/Stock" and spec.get("cloudWorkflow") == WORKFLOWS[task]
             and spec.get("idempotencyScope") == "trade-date", "ports_task_target_invalid")
        validate(config, state)
        calendar = evaluate(task, day, now=self.clock())
        need(calendar.get("businessDate") == day, "ports_task_date_invalid")
        account = config["accounts"]["chaonpu"]
        billing = self.bill("chaonpu", account, self.env)
        only = cloud_only(self.env)
        runners = {} if only else self.runner("chaonpu/Stock", spec.get("runnerName"), account, self.env)
        # A/US share a private ledger publication lock: either active workflow
        # blocks a new production start, including untagged independent runs.
        attempts = [self.active("chaonpu/Stock", wf, account, self.env) for wf in WORKFLOWS.values()]
        active = "no_active_run" if all(x.get("status") == "no_active_run" for x in attempts) else (
            "active" if any(x.get("status") == "active" for x in attempts) else "unknown")
        # Require evidence from the route actually chosen for this account.
        # A prior green Windows run cannot stand in for a new cloud preflight.
        capacity = hosted_capacity(billing, spec, now=self.clock())
        need(not only or capacity == "available", "cloud_only_route_unavailable")
        workflow = CLOUD_WORKFLOWS[task] if capacity == "available" else READY_WINDOWS[task]
        evidence = inspect(self.private_reader(), task, day, self.clock(),
                           spec.get("publicationMode", "formal"), expected_workflow=workflow,
                           expected_calendar_revision=self.env.get("ZIWU_CALENDAR_REVISION") or None)
        source = evidence["sourceSha"]
        closed = calendar["calendarCoverageCurrent"] and calendar["scheduledSessionClosed"]
        report = {"taskId": task + ":" + day, "sourceSha": source,
            "observedAt": evidence["observedAt"], "activeRunCheck": active,
            "calendarCoverageCurrent": calendar["calendarCoverageCurrent"],
            "scheduledSessionClosed": calendar["scheduledSessionClosed"],
            "exchangeSessionVerified": closed and evidence["exchangeSessionVerified"],
            "marketDataReady": closed and evidence["marketDataReady"],
            "selectionInputsVerified": evidence["selectionInputsVerified"],
            "sourceSamplesReady": closed and evidence.get("sourceSamplesReady") is True,
            "postRunValidationRequired": evidence.get("postRunValidationRequired") is True,
            "evidenceStatus": evidence["evidenceStatus"],
            "billing": {"chaonpu": billing}, "runners": {"chaonpu/Stock": runners}}
        self._audits[report["taskId"]] = deepcopy(report)
        return report

    def save(self, *args):
        raise RegistryGuard("read_only_ports_cannot_write")

    def dispatch(self, *args):
        raise RegistryGuard("read_only_ports_cannot_dispatch")


class ProductionPorts(ReadOnlyPorts):
    """Unwired write adapters. A new instance cannot resend old reservations."""
    def __init__(self, env, **kwargs):
        context(dict(env))
        super().__init__(env, **kwargs)
        from scheduler.production_origin import authorize
        authorize(self.env, self.requester, self.reader_factory)
        self._armed, self._accepted = {}, {}

    def original_dispatch_receipt(self, key, workflow, source_sha, owner,
                                  mode, reserved_at, route):
        """Find an original dispatched run by independent, read-only evidence.

        A POST may have reached GitHub even when its response was lost. Never
        issue a second POST, and never infer its identity from the newest run
        alone: the exact job name binds the Stock run to our coordinator.
        """
        need(workflow in WORKFLOWS.values() and isinstance(key, str)
             and type(owner) is int and owner > 0
             and bool(SHA.fullmatch(str(source_sha)))
             and mode in ("formal", "theoretical_catchup")
             and route in ("cloud", "windows"),
             "original_dispatch_identity_invalid")
        try:
            timestamp = datetime.fromisoformat(reserved_at.replace("Z", "+00:00"))
            need(timestamp.tzinfo is not None, "original_dispatch_clock_invalid")
        except (ValueError, AttributeError):
            raise RegistryGuard("original_dispatch_clock_invalid") from None
        after = timestamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path = (PRIVATE + "/actions/workflows/" + workflow + "/runs"
                + "?event=workflow_dispatch&branch=main&created="
                + quote(">=" + after, safe="") + "&per_page=100")
        try:
            listing = self.private_reader().get(path)
            rows = listing.get("workflow_runs")
            count = listing.get("total_count")
            need(type(count) is int and 0 <= count <= 100
                 and isinstance(rows, list) and len(rows) == count,
                 "original_dispatch_listing_incomplete")
            found = []
            expected = f"effect-v1:{key}:{owner}:{mode}"
            for candidate in rows:
                if (not isinstance(candidate, dict)
                        or type(candidate.get("id")) is not int
                        or not RUN_ID.fullmatch(str(candidate["id"]))):
                    raise RegistryGuard("original_dispatch_listing_invalid")
                if (candidate.get("event") != "workflow_dispatch"
                        or candidate.get("head_branch") != "main"
                        or candidate.get("path", "").split("@")[0]
                            != ".github/workflows/" + workflow
                        or candidate.get("head_sha") != source_sha
                        or candidate.get("run_attempt") != 1):
                    continue
                try:
                    created = datetime.fromisoformat(
                        candidate["created_at"].replace("Z", "+00:00"))
                    need(created.tzinfo is not None
                         and created.astimezone(timezone.utc)
                             >= timestamp.astimezone(timezone.utc),
                         "original_dispatch_created_before_reservation")
                except (KeyError, ValueError, AttributeError, TypeError):
                    raise RegistryGuard("original_dispatch_created_at_invalid") from None
                dispatch_inputs(candidate, key, owner, route, mode)
                rid = candidate["id"]
                jobs = self.private_reader().get(
                    PRIVATE + f"/actions/runs/{rid}/jobs?filter=latest&per_page=100")
                candidates = jobs.get("jobs")
                need(type(jobs.get("total_count")) is int
                     and isinstance(candidates, list)
                     and jobs["total_count"] == len(candidates)
                     and len(candidates) <= 100,
                     "original_dispatch_jobs_incomplete")
                if len(candidates) == 1 and candidates[0].get("name") == expected:
                    need(candidates[0].get("run_id") == rid,
                         "original_dispatch_job_identity_invalid")
                    found.append((candidate, candidates[0]))
            need(len(found) <= 1, "multiple_original_dispatch_candidates")
            return found[0] if found else None
        except RegistryGuard:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise RegistryGuard("original_dispatch_read_unavailable") from None

    def recover_uncertain_dispatch(self, key, workflow, arm, owner, mode,
                                   reserved_at):
        """Bounded read-only recovery of the ONE ambiguous POST; no redispatch."""
        for index in range(15):
            receipt = self.original_dispatch_receipt(
                key, workflow, arm["sourceSha"], owner, mode, reserved_at,
                arm["route"])
            if receipt is not None:
                return receipt[0]["id"]
            if index < 14:
                time.sleep(2)
        raise RegistryGuard("original_dispatch_unconfirmed_no_retry")

    def retire_failed_cloud_admission(self, cfg, state, blob, row):
        """One-shot recovery only for an observed, failed pre-business gate.

        A reservation is not proof that no POST occurred. Match the unique
        actual failed Stock job, including any already-bound run ID, using
        independent Actions metadata before archiving for one retry.
        """
        key = row["id"]
        need(row["route"] == "cloud"
             and row["task"] in ("stock_a", "stock_us")
             and row.get("publicationMode") in ("formal", "theoretical_catchup")
             and ((row["status"] == "reserved" and row.get("runId") is None)
                  or (row["status"] == "hold" and type(row.get("runId")) is int
                      and row["runId"] > 0))
             and bool(SHA.fullmatch(str(row.get("sourceSha", "")))),
             "cloud_admission_recovery_scope_invalid")
        need(not any(x.get("id") == key for x in
                     state.get("retiredPrebusinessFailures", []))
             and not any(x.get("id") == key for x in
                         state.get("retiredPrebusinessReservations", []))
             and not any(x.get("id") == key for x in
                         state.get("retiredNoEffectFailures", [])),
             "prebusiness_recovery_once_per_session")
        receipt = self.original_dispatch_receipt(
            key, row["workflow"], row["sourceSha"], row["coordinatorRunId"],
            row.get("publicationMode", "formal"), row["createdAt"], row["route"])
        need(receipt is not None, "cloud_original_dispatch_not_proven")
        candidate, job = receipt
        need(row.get("runId") is None or candidate["id"] == row["runId"],
             "cloud_original_bound_run_mismatch")
        coordinator = self.private_reader().get(
            PUBLIC + f"/actions/runs/{row['coordinatorRunId']}")
        coordinator_paths = (".github/workflows/production-dispatch.yml",)
        if row["task"] == "stock_us":
            coordinator_paths += (".github/workflows/stock-us.yml",)
        need(coordinator.get("id") == row["coordinatorRunId"]
             and coordinator.get("repository", {}).get("full_name") == "chaonpu/Runner"
             and coordinator.get("path", "").split("@")[0] in coordinator_paths
             and coordinator.get("event") == "workflow_dispatch"
             and coordinator.get("head_branch") == "main"
             and coordinator.get("run_attempt") == 1
             and coordinator.get("status") == "completed"
             and coordinator.get("conclusion") == "failure",
             "cloud_original_coordinator_not_failed")
        if "inputs" in coordinator and coordinator["inputs"] is not None:
            inputs = coordinator["inputs"]
            dedicated_us = coordinator.get("path", "").split("@")[0] == ".github/workflows/stock-us.yml"
            need(isinstance(inputs, dict)
                 and (inputs.get("task") == row["task"]
                      or (dedicated_us and "task" not in inputs
                          and inputs.get("execute") in (True, "true")))
                 and inputs.get("business_date") in (None, "", key.split(":", 1)[1]),
                 "cloud_original_coordinator_inputs_conflict")
        run = self.run("chaonpu/Stock", candidate["id"])
        need(run.get("id") == candidate["id"]
             and run.get("repository", {}).get("full_name") == "chaonpu/Stock"
             and run.get("head_sha") == row["sourceSha"]
             and run.get("event") == "workflow_dispatch"
             and run.get("head_branch") == "main"
             and run.get("path", "").split("@")[0]
                == ".github/workflows/" + row["workflow"]
             and run.get("run_attempt") == 1
             and run.get("actor", {}).get("login") == "chaonpu"
             and run.get("status") == "completed"
             and run.get("conclusion") == "failure"
             and job.get("status") == "completed"
             and job.get("conclusion") == "failure",
             "cloud_original_failed_run_not_attested")
        steps = job.get("steps")
        need(isinstance(steps, list) and len(steps) >= 2
             and all(isinstance(x, dict) for x in steps)
             and len({x.get("name") for x in steps}) == len(steps),
             "cloud_failure_steps_invalid")
        gate = "Admit exact RUNNER task and Stock run binding before coordinated business"
        gates = [i for i, x in enumerate(steps) if x.get("name") == gate]
        need(len(gates) == 1 and steps[gates[0]].get("conclusion") == "failure"
             and sum(x.get("conclusion") == "failure" for x in steps) == 1,
             "cloud_admission_failure_not_unique")
        cleanup = ("Complete job", "Post Checkout repository",
                   "Post Checkout theoretical-holdings repository",
                   "Post Restore isolated cloud pip downloads")
        need(all(x.get("conclusion") == "skipped"
                 or (x.get("name") in cleanup and x.get("conclusion") == "success")
                 for x in steps[gates[0] + 1:]),
             "cloud_post_gate_business_not_proven_absent")
        required_skips = (
            "Check coordinated settled inputs are still current",
            "Reconcile verified A-share ledger projection",
            "Reconcile verified US ledger projection",
            "Run A-share strategy with retry", "Run US strategy with retry",
            "Verify approved mobile HTML full report",
            "Verify private snapshot contract",
            "Publish verified snapshot and ledger to private database",
            "Synchronize coordinated inputs to the confirmed settled ledger",
            "Save successful strategy state",
            "Verify and attest published ledger receipt",
            "Send A-share mail only after verified ledger publication",
            "Send US mail only after verified ledger publication",
        )
        phases = {x["name"]: x.get("conclusion") for x in steps}
        need(phases.get("Publish verified snapshot and ledger to private database") == "skipped"
             and phases.get("Save successful strategy state") == "skipped"
             and phases.get("Verify and attest published ledger receipt") == "skipped"
             and phases.get("Run A-share strategy with retry" if row["task"] == "stock_a"
                            else "Run US strategy with retry") == "skipped"
             and all(phases.get(name) in (None, "skipped") for name in required_skips),
             "cloud_business_effect_not_proven_absent")
        archived = deepcopy(row)
        archived.update(status="hold", runId=run["id"])
        next_state = deepcopy(state)
        next_state["tasks"] = [x for x in state["tasks"] if x.get("id") != key]
        next_state.setdefault("retiredPrebusinessFailures", []).append(archived)
        validate(cfg, next_state)
        self.requester(self.env["GH_TOKEN"], "PUT", PUBLIC + "/contents/" + REGISTRY, {
            "branch": "main", "sha": blob,
            "message": "Archive proven failed cloud prebusiness admission for one retry",
            "content": base64.b64encode((json.dumps(next_state, indent=2) + "\n").encode()).decode(),
        })
        c, saved, _ = self.load()
        need(c == cfg and saved == next_state, "cloud_recovery_commit_unverified")
        return {"status": "cloud_admission_recovery_attested", "taskId": key,
                "originalRunId": run["id"], "businessVerified": False,
                "archived": True, "dispatches": 0}

    def _verify_a_share_calculation(self, row, coordinator, run, job, steps):
        """Check the original formal cloud trace, never the current Stock HEAD."""
        session = evaluate("stock_a", now=self.clock())
        day = session.get("businessDate")
        need(isinstance(day, str) and row["id"] == "stock_a:" + day
             and all(session.get(k) is True for k in (
                 "calendarCoverageCurrent", "scheduledSessionClosed", "publishedScheduleMatched"))
             and self.env.get("REQUEST_TASK") == "stock_a"
             and self.env.get("GITHUB_WORKFLOW_REF") == WORKFLOW_REF
             and self.env.get("REQUEST_BUSINESS_DATE") in (None, "", day)
             and context(self.env) != row["coordinatorRunId"],
             "cloud_a_recovery_session_mismatch")
        need(coordinator.get("actor", {}).get("login") == "chaonpu"
             and job.get("head_sha") == row["sourceSha"]
             and job.get("head_branch") == "main" and job.get("run_attempt") == 1
             and job.get("runner_group_name") == "GitHub Actions"
             and job.get("labels") == ["ubuntu-latest"],
             "cloud_a_original_identity_unverified")
        dispatch_inputs(run, row["id"], row["coordinatorRunId"], "cloud", "formal")
        # Every completed pre-calculation step must be a known non-publishing
        # prerequisite. New workflow steps must be reviewed before recovery.
        need(steps[0]["name"] == "Set up job" and steps[0].get("number") == 1
             and steps[-1]["name"] == "Complete job" and steps[-1]["conclusion"] == "success"
             and all(s.get("status") == "completed" and type(s.get("number")) is int
                     and s["number"] > 0 for s in steps)
             and all(a["number"] < b["number"] for a, b in zip(steps, steps[1:])),
             "cloud_a_step_order_unverified")
        calendar = [s["name"] for s in steps
                    if re.fullmatch(r"Attest calendar snapshot [a-f0-9]{64}", s["name"])]
        original_revision = run.get("inputs", {}).get("calendar_revision")
        need(len(calendar) == 1 and (original_revision is None
             or calendar[0].split()[-1] == original_revision), "cloud_a_calendar_unverified")
        required = (
            "Set up job", "Validate optional Runner task identity",
            "Checkout repository", "Verify private database write token",
            "Checkout theoretical-holdings repository",
            "Verify authoritative database bytes before business changes",
            "Install coordinator-pinned public calendar snapshot", calendar[0],
            "Admit exact RUNNER task and Stock run binding before coordinated business",
            "Check coordinated settled inputs are still current",
            "Skip completed A-share session", "Install dependencies",
        )
        setup = set(required) | {
            "Restore rebuildable ETF response cache", "Use hosted Python 3.13 from the tool cache",
            "Restore isolated cloud pip downloads", "Select hosted Node 22 from the tool cache",
            "Save isolated cloud pip downloads",
        }
        strategy = "Run A-share strategy with retry"
        order = [s["name"] for s in steps]
        index = order.index(strategy)
        before = steps[:index]
        need(tuple(s["name"] for s in before if s["name"] in required
                   and s["conclusion"] == "success") == required
             and all(s["conclusion"] == "skipped" or
                     (s["name"] in setup and s["conclusion"] == "success") for s in before)
             and "Reconcile verified A-share ledger projection" in order[:index],
             "cloud_a_setup_unverified")

    def retire_failed_cloud_no_effect(self, cfg, state, blob, row):
        """Archive one proven failed computation or snapshot contract with no effect.

        The exact original coordinated formal run must fail during calculation.
        US alone also permits a failed read-only snapshot contract after a
        successful strategy and HTML verification.
        All publication/receipt/mail steps must be independently SKIPPED.
        Unknown metadata, other failures, or a second retry fail closed.
        """
        key = row["id"]
        task = row.get("task")
        is_a = task == "stock_a"
        market = "A-share" if is_a else "US"
        need(task in WORKFLOWS and row.get("workflow") == WORKFLOWS[task]
             and row.get("route") == "cloud"
             and row.get("publicationMode") == "formal"
             and row.get("status") == "hold"
             and type(row.get("runId")) is int
             and bool(SHA.fullmatch(str(row.get("sourceSha", "")))),
             "cloud_noeffect_scope_invalid")
        for field in ("retiredPrebusinessFailures", "retiredPrebusinessReservations",
                      "retiredNoEffectFailures"):
            need(not any(x.get("id") == key for x in state.get(field, [])),
                 "cloud_noeffect_once_per_session")
        receipt = self.original_dispatch_receipt(
            key, row["workflow"], row["sourceSha"], row["coordinatorRunId"],
            row["publicationMode"], row["createdAt"], row["route"])
        need(receipt is not None, "cloud_noeffect_original_dispatch_unverified")
        original, job = receipt
        need(original.get("id") == row["runId"], "cloud_original_bound_run_mismatch"
             if is_a else "cloud_noeffect_run_binding_mismatch")
        strategy = f"Run {market} strategy with retry"
        steps = job.get("steps")
        need(isinstance(steps, list) and len(steps) >= 2
             and all(isinstance(x, dict) and isinstance(x.get("name"), str)
                     and x.get("conclusion") in ("success", "failure", "skipped") for x in steps)
             and len({x["name"] for x in steps}) == len(steps),
             "cloud_noeffect_steps_invalid")
        phase = {x["name"]: x["conclusion"] for x in steps}
        # Leave the separate, strictly pre-business admission contract intact.
        if is_a and phase.get(strategy) == "skipped":
            raise RegistryGuard("cloud_strategy_noeffect_phase_unverified")
        coordinator = self.private_reader().get(
            PUBLIC + f"/actions/runs/{row['coordinatorRunId']}")
        coordinator_paths = (".github/workflows/production-dispatch.yml",)
        if not is_a:
            coordinator_paths += (".github/workflows/stock-us.yml",)
        need(coordinator.get("id") == row["coordinatorRunId"]
             and coordinator.get("repository", {}).get("full_name") == "chaonpu/Runner"
             and coordinator.get("path", "").split("@")[0] in coordinator_paths
             and coordinator.get("event") == "workflow_dispatch"
             and coordinator.get("head_branch") == "main"
             and coordinator.get("run_attempt") == 1
             and coordinator.get("status") == "completed"
             and coordinator.get("conclusion") == "failure",
             "cloud_noeffect_coordinator_unverified")
        if coordinator.get("inputs") is not None:
            inputs = coordinator["inputs"]
            dedicated = is_a or coordinator.get("path", "").split("@")[0].endswith("/stock-us.yml")
            need(isinstance(inputs, dict)
                 and (not is_a or inputs.get("execute") in (True, "true"))
                 and (inputs.get("task") == task
                      or (dedicated and "task" not in inputs
                          and inputs.get("execute") in (True, "true")))
                 and inputs.get("business_date") in (None, "", key.split(":", 1)[1]),
                 "cloud_noeffect_coordinator_inputs_unverified")
        run = self.run(row["repo"], original["id"])
        need(run.get("id") == row["runId"]
             and run.get("repository", {}).get("full_name") == "chaonpu/Stock"
             and run.get("head_sha") == row["sourceSha"]
             and run.get("path", "").split("@")[0] == ".github/workflows/" + WORKFLOWS[task]
             and run.get("event") == "workflow_dispatch"
             and run.get("head_branch") == "main"
             and run.get("run_attempt") == 1
             and run.get("actor", {}).get("login") == "chaonpu"
             and run.get("status") == "completed" and run.get("conclusion") == "failure"
             and job.get("status") == "completed" and job.get("conclusion") == "failure",
             "cloud_noeffect_original_run_unverified")
        html_report = "Verify approved mobile HTML full report"
        snapshot_contract = "Verify private snapshot contract"
        strategy_failed = phase.get(strategy) == "failure"
        snapshot_failed = (
            not is_a and phase.get(strategy) == "success"
            and phase.get("Show generated result summary") == "success"
            and phase.get(html_report) == "success"
            and phase.get(snapshot_contract) == "failure"
        )
        need((strategy_failed or snapshot_failed)
             and sum(x.get("conclusion") == "failure" for x in steps) == 1,
             "cloud_strategy_noeffect_phase_unverified")
        failed_step = strategy if strategy_failed else snapshot_contract
        need(len(steps) >= 12, "cloud_noeffect_steps_invalid")
        if is_a:
            self._verify_a_share_calculation(row, coordinator, run, job, steps)
        for name in (
            "Validate optional Runner task identity",
            "Verify authoritative database bytes before business changes",
            "Admit exact RUNNER task and Stock run binding before coordinated business",
            "Check coordinated settled inputs are still current",
            "Skip completed A-share session" if is_a else "Validate cloud catalog",
        ):
            need(phase.get(name) == "success", "cloud_noeffect_prerequisite_unverified")
        if strategy_failed:
            for name in (html_report, snapshot_contract):
                need(phase.get(name) == "skipped",
                     "cloud_noeffect_publication_not_skipped")
        else:
            order = [x["name"] for x in steps]
            need(order.index(strategy) < order.index("Show generated result summary")
                 < order.index(html_report) < order.index(snapshot_contract),
                 "cloud_noeffect_snapshot_phase_order_unverified")
        effects = (
            "Publish verified snapshot and ledger to private database",
            "Synchronize coordinated inputs to the confirmed settled ledger",
            "Save successful strategy state",
            "Verify and attest published ledger receipt",
            f"Send {market} mail only after verified ledger publication",
            f"Seal postrun-verified {market} code and rule fingerprint",
        )
        for name in (f"Reconcile verified {market} ledger projection", *effects):
            need(phase.get(name) == "skipped", "cloud_noeffect_publication_not_skipped")
        failure_index = next(i for i, x in enumerate(steps) if x["name"] == failed_step)
        cleanup_only = {
            "Show generated result summary", "Save failure-safe caches",
            "Post Checkout theoretical-holdings repository",
            "Post Checkout repository", "Post Restore isolated cloud pip downloads",
            "Complete job",
        }
        if is_a:
            cleanup_only.update({
                "Check rebuildable ETF cache directory without hashing quote files",
                "Checkpoint rebuildable ETF response cache",
            })
            effects = (html_report, snapshot_contract, *effects)
        if snapshot_failed or is_a:
            # Every effect must occur after the failing validation, never before.
            order = [x["name"] for x in steps]
            for name in effects:
                need(order.index(name) > failure_index,
                     "cloud_noeffect_snapshot_phase_order_unverified")
        need(all(x.get("conclusion") == "skipped"
                 or (x.get("name") in cleanup_only and x.get("conclusion") == "success")
                 for x in steps[failure_index + 1:]),
             "cloud_noeffect_postfailure_work_unverified")
        next_state = deepcopy(state)
        next_state["tasks"] = [x for x in state["tasks"] if x.get("id") != key]
        next_state.setdefault("retiredNoEffectFailures", []).append(deepcopy(row))
        validate(cfg, next_state)
        self.requester(self.env["GH_TOKEN"], "PUT", PUBLIC + "/contents/" + REGISTRY, {
            "branch": "main", "sha": blob,
            "message": f"Archive attested zero-effect {market} failure for one controlled retry",
            "content": base64.b64encode(
                (json.dumps(next_state, indent=2) + "\n").encode()
            ).decode(),
        })
        c, saved, _ = self.load()
        need(c == cfg and saved == next_state, "cloud_noeffect_archive_unconfirmed")
        return {"status": "cloud_noeffect_recovery_attested", "taskId": key,
                "originalRunId": row["runId"], "businessVerified": False,
                "archived": True, "dispatches": 0}

    def retire_prebusiness_hold(self, task, day):
        """One strictly attested failure with no business effect may be re-dispatched.

        Original coordinator/run/SHA provenance remains in the appropriate
        retired audit field. Only explicitly proven pre-business failures or
        the narrow cloud zero-effect failure contract qualify.
        """
        context(self.env)
        key = task + ":" + day
        cfg, state, blob = self.load()
        need(cfg.get("dispatchEnabled") is False and "activeLease" not in cfg
             and all(not x.get("enabledForDispatch") for x in cfg["tasks"].values()),
             "prebusiness_recovery_requires_closed_permits")
        old = [x for x in state["tasks"] if x.get("id") == key]
        need(len(old) == 1, "prebusiness_original_task_missing")
        row = old[0]
        if row.get("route") == "cloud" and row.get("status") in ("reserved", "hold"):
            if row.get("status") == "hold" and (row.get("task") == "stock_us"
                    or (row.get("task") == "stock_a" and row.get("publicationMode") == "formal")):
                try:
                    return self.retire_failed_cloud_no_effect(cfg, state, blob, row)
                except RegistryGuard as exc:
                    # Only a proven NON-strategy failure may fall through to
                    # the existing prebusiness admission recovery contract.
                    if str(exc) != "cloud_strategy_noeffect_phase_unverified":
                        raise
            return self.retire_failed_cloud_admission(cfg, state, blob, row)
        if row.get("status") == "reserved":
            raise RegistryGuard("prebusiness_recovery_scope_invalid")
        need(row.get("status") == "hold" and row.get("task") in ("stock_a", "stock_us")
             and row["task"] == task and row.get("route") == "windows"
             and row.get("publicationMode") in ("formal", "theoretical_catchup")
             and type(row.get("runId")) is int
             and bool(SHA.fullmatch(str(row.get("sourceSha", "")))),
             "prebusiness_recovery_scope_invalid")
        need(not any(x.get("id") == key for x in state.get("retiredPrebusinessFailures", [])),
             "prebusiness_recovery_once_per_session")
        run = self.run(row["repo"], row["runId"])
        need(run.get("id") == row["runId"]
             and run.get("repository", {}).get("full_name") == "chaonpu/Stock"
             and run.get("path", "").split("@")[0] == ".github/workflows/" + row["workflow"]
             and run.get("event") == "workflow_dispatch"
             and run.get("head_branch") == "main"
             and run.get("head_sha") == row["sourceSha"]
             and run.get("run_attempt") == 1
             and run.get("actor", {}).get("login") == "chaonpu"
             and run.get("status") == "completed" and run.get("conclusion") == "failure",
             "prebusiness_original_run_unverified")
        jobs = self.private_reader().get(
            PRIVATE + f"/actions/runs/{row['runId']}/jobs?filter=latest&per_page=100")
        need(jobs.get("total_count") == 1 and len(jobs.get("jobs", [])) == 1,
             "prebusiness_jobs_incomplete")
        job = jobs["jobs"][0]
        need(job.get("run_id") == row["runId"] and job.get("status") == "completed"
             and job.get("conclusion") == "failure"
             and job.get("name") ==
                 f"effect-v1:{key}:{row['coordinatorRunId']}:{row['publicationMode']}",
             "prebusiness_job_identity_unverified")
        steps = job.get("steps")
        need(isinstance(steps, list) and
             len({s.get("name") for s in steps if isinstance(s, dict)}) == len(steps),
             "prebusiness_step_trace_invalid")
        phases = {s["name"]: s.get("conclusion") for s in steps}
        # Only a named pre-business Git transport stage may qualify. A failed
        # source route was already eligible; the Windows database checkout
        # retry-route failure is equally pre-business and has no ledger effects.
        route_phase = (
            "Prepare verified job-scoped GitHub route before Windows checkout",
            "Bootstrap job-scoped Git route; probe only when source fetch is required",
            "Refresh verified Git route before Windows win_db retry 2",
            "Refresh verified Git route before Windows win_db retry 3",
        )
        # GitHub can fail while preparing action downloads before the first
        # workflow step exists. Accept only that exact one-step completed trace;
        # missing, extra, skipped or successful setup records cannot qualify.
        setup_only = (len(steps) == 1 and steps[0].get("name") == "Set up job"
                      and steps[0].get("number") == 1
                      and steps[0].get("status") == "completed"
                      and steps[0].get("conclusion") == "failure")
        if not setup_only:
            need(sum(phases.get(name) == "failure" for name in route_phase) == 1,
                 "prebusiness_not_known_git_route_failure")
            failing_step = next(name for name in route_phase if phases.get(name) == "failure")
            failure_index = next(i for i, step in enumerate(steps)
                                 if step["name"] == failing_step and step["conclusion"] == "failure")
            if failing_step.startswith("Refresh verified Git route before Windows win_db"):
                need(phases.get("Verify private database write token") == "success"
                     and phases.get("Windows private database checkout attempt 1 (pre-business only)")
                     in ("success", "failure")
                     and phases.get("Verify bounded Windows Stock source recovery before strategy")
                     == "success",
                     "prebusiness_database_recovery_prerequisite_missing")
            # GitHub post-job cleanup is permitted only for the specifically
            # recorded Git checkout that failed before strategy. No other step
            # after the failure may run.
            cleanup = (
                "Complete job",
                "Post Windows private database checkout attempt 1 (pre-business only)",
                "Post Windows private database checkout attempt 2 (pre-business only)",
                "Post Windows private database checkout attempt 3 (pre-business only)",
            )
            need(all(step["name"] in cleanup or step.get("conclusion") == "skipped"
                     for step in steps[failure_index + 1:]),
                 "prebusiness_postfailure_work_must_be_skipped")
        # Require the entire calculation -> publication pipeline never began.
        no_effect = ("Run A-share strategy with retry", "Run US strategy with retry",
                     "Verify approved mobile HTML full report",
                     "Verify private snapshot contract",
                     "Publish verified snapshot and ledger to private database",
                     "Synchronize coordinated inputs to the confirmed settled ledger",
                     "Save successful strategy state",
                     "Verify and attest published ledger receipt",
                     "Send A-share mail only after verified ledger publication",
                     "Send US mail only after verified ledger publication")
        name = "Run A-share strategy with retry" if task == "stock_a" else "Run US strategy with retry"
        need(setup_only or (phases.get(name) == "skipped"
             and phases.get("Publish verified snapshot and ledger to private database") == "skipped"
             and phases.get("Save successful strategy state") == "skipped"
             and phases.get("Verify and attest published ledger receipt") == "skipped"
             and all(phases.get(p) in (None, "skipped") for p in no_effect)),
             "prebusiness_effect_not_proven_absent")
        next_state = deepcopy(state)
        next_state["tasks"] = [x for x in state["tasks"] if x.get("id") != key]
        next_state.setdefault("retiredPrebusinessFailures", []).append(deepcopy(row))
        validate(cfg, next_state)
        # A single CAS write changes both active and archived metadata atomically.
        self.requester(self.env["GH_TOKEN"], "PUT", PUBLIC + "/contents/" + REGISTRY, {
            "branch": "main", "sha": blob,
            "message": "Archive verified prebusiness failure for bounded retry",
            "content": base64.b64encode((json.dumps(next_state, indent=2) + "\n").encode()).decode(),
        })
        c, saved, _ = self.load()
        need(c == cfg and saved == next_state, "prebusiness_recovery_commit_unverified")
        return {"status": "prebusiness_recovery_attested", "taskId": key,
                "originalRunId": row["runId"], "businessVerified": False,
                "archived": True, "dispatches": 0}

    def save(self, config, before, after, sha, env):
        need(context(env) == context(self.env), "ports_owner_mismatch")
        live_config, live_state, live_sha = self.load()
        need((live_config, live_state, live_sha) == (config, before, sha), "ports_registry_drift")
        key = verify_change(config, before, after, context(self.env))
        row = next(x for x in after["tasks"] if x["id"] == key)
        need(config.get("dispatchEnabled") is True
             and config["tasks"][row["task"]].get("enabledForDispatch") is True,
             "ports_production_disabled")
        old = next((x for x in before["tasks"] if x["id"] == key), None)
        if old is None:
            route, source = readiness(self, config, before, row["task"], key.split(":")[1], self.clock)
            need(route == row["route"], "ports_reservation_route_changed")
        elif old.get("runId") is None:
            accepted = self._accepted.get(key)
            need(accepted is not None and accepted["runId"] == row.get("runId"),
                 "ports_original_dispatch_not_known")
            run = self.run(row["repo"], row["runId"])
            need(run.get("head_sha") == accepted["sourceSha"], "ports_binding_source_changed")
            dispatch_inputs(run, key, context(self.env), row["route"], row.get("publicationMode", "formal"))
            observe_run(config, after, key, run, at=row["updatedAt"])
        else:
            # A caller cannot mark progress based on a fabricated green dict.
            run = self.run(row["repo"], row["runId"])
            expected = observe_run(config, before, key, run, at=row["updatedAt"])
            need(expected == after, "ports_run_transition_unverified")
        result = registry_save(config, before, after, sha, self.env, requester=self.requester)
        if old is None:
            # Arm only a reservation created by THIS adapter, after confirmed
            # storage. Existing reservations are intentionally never armed.
            confirmed_state, confirmed_sha = confirm_persisted_state(
                self, config, before, after, sha)
            self._armed[key] = {"sha": confirmed_sha, "sourceSha": source, "route": route,
                                "publicationMode": row.get("publicationMode", "formal")}
        return result

    def dispatch(self, repo, workflow, payload):
        context(self.env)
        need(repo == "chaonpu/Stock" and workflow in WORKFLOWS.values()
             and isinstance(payload, dict) and set(payload) == {"ref", "inputs", "return_run_details"}
             and payload.get("ref") == "main" and payload.get("return_run_details") is True,
             "ports_dispatch_target_invalid")
        inputs = payload.get("inputs")
        need(isinstance(inputs, dict) and {"task_id", "coordinator_run_id", "force_run", "runner_mode"}.issubset(inputs)
             and set(inputs).issubset({"task_id", "coordinator_run_id", "force_run", "runner_mode", "publication_mode", "calendar_revision"}),
             "ports_dispatch_inputs_invalid")
        need(not cloud_only(self.env) or inputs.get("runner_mode") == "ubuntu",
             "cloud_only_dispatch_rejected")
        expected_calendar = self.env.get("ZIWU_CALENDAR_REVISION", "")
        need((bool(re.fullmatch(r"[0-9a-f]{64}", expected_calendar))
              and inputs.get("calendar_revision") == expected_calendar)
             if expected_calendar else "calendar_revision" not in inputs,
             "ports_calendar_revision_conflict")
        key = inputs.get("task_id")
        need(isinstance(key, str) and key in self._armed, "ports_reservation_not_armed")
        arm = self._armed.pop(key)  # Consume before any uncertain network call.
        task, day = key.split(":", 1)
        need(WORKFLOWS.get(task) == workflow and inputs.get("coordinator_run_id") == self.env["GITHUB_RUN_ID"]
             and inputs.get("force_run") == "false"
             and inputs.get("publication_mode", "formal") == arm.get("publicationMode", "formal")
             and inputs.get("runner_mode") == ("ubuntu" if arm["route"] == "cloud" else "windows"),
             "ports_dispatch_inputs_conflict")
        cfg, state, sha = self.load()
        rows = [x for x in state["tasks"] if x["id"] == key]
        need(sha == arm["sha"] and len(rows) == 1 and rows[0]["status"] == "reserved"
             and rows[0]["coordinatorRunId"] == context(self.env) and rows[0].get("runId") is None,
             "ports_reservation_drift")
        need(readiness(self, cfg, state, task, day, self.clock) == (arm["route"], arm["sourceSha"]),
             "ports_dispatch_readiness_changed")
        try:
            response = self.requester(self.env.get("CHAONPU_ACTIONS_READ_TOKEN", ""), "POST",
                PRIVATE + "/actions/workflows/" + workflow + "/dispatches", payload)
            rid = response.get("workflow_run_id") if isinstance(response, dict) else None
        except RegistryGuard as exc:
            if str(exc) != "ports_response_uncertain_no_retry":
                raise
            rid = None
        # Recover the original task identity only from a uniquely matching
        # workflow run AND its job binding; never repeat an ambiguous POST.
        if rid is None:
            rid = self.recover_uncertain_dispatch(
                key, workflow, arm, context(self.env), arm["publicationMode"],
                rows[0]["createdAt"])
        need(type(rid) is int and RUN_ID.fullmatch(str(rid)),
             "ports_dispatch_id_unknown_no_retry")
        self._accepted[key] = {"runId": rid, "sourceSha": arm["sourceSha"]}
        return {"workflow_run_id": rid}

    def finish(self, session):
        """The only verified transition: live original Run + private attestation."""
        from scheduler.production_effect import verify as verify_effect
        from copy import deepcopy
        context(self.env)
        config, state, sha = self.load()
        rows = [r for r in state["tasks"] if r["id"] == session["taskId"]]
        need(len(rows) == 1, "effect_task_not_unique")
        row = rows[0]
        need(row["status"] == "awaiting_effect_verification"
             and row["coordinatorRunId"] == context(self.env)
             and row["runId"] == session["runId"] and row.get("sourceSha") == session["sourceSha"],
             "effect_original_session_mismatch")
        run = self.run(row["repo"], row["runId"])
        jobs = self.private_reader().get(PRIVATE+f"/actions/runs/{row['runId']}/jobs?filter=latest&per_page=100")
        proof = verify_effect(run, jobs, row, expected_calendar_revision=self.env.get("ZIWU_CALENDAR_REVISION") or None)
        after = deepcopy(state)
        entry = next(x for x in after["tasks"] if x["id"] == row["id"])
        entry.update(status="verified", updatedAt=self.clock().isoformat())
        validate(config, after)
        # Generic save/verify_change still cannot write 'verified'. Only this
        # method obtains the required metadata independently from GitHub.
        response = self.requester(self.env["GH_TOKEN"], "PUT", PUBLIC+"/contents/"+REGISTRY, {
            "branch":"main", "sha":sha, "message":"Verify original production task effect",
            "content":base64.b64encode((json.dumps(after,indent=2)+"\n").encode()).decode()})
        need(isinstance(response.get("content"),dict), "effect_write_unconfirmed")
        # main can still show the exact pre-write snapshot. Retry only reads,
        # never the verified transition or the business dispatch.
        confirm_persisted_state(self, config, state, after, sha)
        return dict(proof, taskId=row["id"], status="verified", businessVerified=True, safeToRetry=False)


def public_report(config, state, audit):
    """Fixed output shape; never copy remote response fields into public logs."""
    return {"mode": "live_read_only_production_ports", "taskId": audit["taskId"],
        "registeredProductionTasks": len(state["tasks"]),
        "sourceCommitEvidenceRead": bool(SHA.fullmatch(audit["sourceSha"])),
        "activeRunCheck": audit["activeRunCheck"], "calendarCoverageCurrent": audit["calendarCoverageCurrent"],
        "scheduledSessionClosed": audit["scheduledSessionClosed"], "evidenceStatus": audit["evidenceStatus"],
        "exchangeSessionVerified": audit["exchangeSessionVerified"], "marketDataReady": audit["marketDataReady"],
        "selectionInputsVerified": audit["selectionInputsVerified"],
        "productionSwitchOff": config.get("dispatchEnabled") is False,
        "dispatchAuthorized": False, "registryWriteAuthorized": False,
        "databaseWriteAuthorized": False, "automaticRetryAuthorized": False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", choices=sorted(WORKFLOWS), required=True)
    parser.add_argument("--business-date", default="")
    args = parser.parse_args()
    try:
        env = dict(os.environ)
        need(env.get("GITHUB_REPOSITORY") == "chaonpu/Runner" and env.get("GITHUB_ACTOR") == "chaonpu"
             and env.get("GITHUB_REF") == "refs/heads/main" and env.get("GITHUB_RUN_ATTEMPT") == "1"
             and env.get("GITHUB_EVENT_NAME") in ("push", "workflow_dispatch")
             and env.get("GITHUB_WORKFLOW_REF") in (
                "chaonpu/Runner/.github/workflows/validate.yml@refs/heads/main",
                "chaonpu/Runner/.github/workflows/production-dispatch.yml@refs/heads/main"),
             "ports_read_only_context_untrusted")
        ports = ReadOnlyPorts(env)  # Never instantiate ProductionPorts here.
        cfg, state, _ = ports.load()
        need(cfg.get("dispatchEnabled") is False and all(
            x.get("enabledForDispatch") is False for x in cfg["tasks"].values()), "ports_lock_not_off")
        day = evaluate(args.task, args.business_date).get("businessDate")
        need(isinstance(day, str), "ports_calendar_unavailable")
        result = public_report(cfg, state, ports.audit(cfg, state, args.task, day))
    except Exception:
        result = {"mode": "live_read_only_production_ports", "status": "hold_untrusted_or_unavailable",
                  "dispatchAuthorized": False, "registryWriteAuthorized": False,
                  "databaseWriteAuthorized": False, "automaticRetryAuthorized": False}
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


