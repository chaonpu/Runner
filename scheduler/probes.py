"""Cloud-side read-only Actions/Billing/Runner preflight.

The publicly visible coordinator never downloads repository contents and never
makes API POST/PATCH/DELETE requests. All error messages are sanitized.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
import math
import os
import time
import urllib.error
import urllib.request
from typing import Any

API_ROOT = "https://api.github.com"
VERSION = "2026-03-10"

def retryable_get_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (500, 502, 503, 504)
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))

def safe_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return "permission_denied"
        if exc.code == 404:
            return "not_found"
        if exc.code == 429:
            return "rate_limited"
        if 500 <= exc.code <= 599:
            return "github_unavailable"
        return "http_error"
    if isinstance(exc, (TimeoutError, urllib.error.URLError, OSError)):
        return "network_unavailable"
    return "invalid_response"

class GitHubReadOnly:
    def __init__(self, token: str):
        self.token = token

    def get(self, path: str) -> dict[str, Any]:
        if not self.token:
            raise ValueError("missing read-only credential")
        if (not path.startswith("/repos/") and
            not path.startswith("/users/") and
            not path.startswith("/organizations/")):
            raise ValueError("outside approved GitHub API families")
        if "//" in path or ".." in path or " " in path:
            raise ValueError("unsafe path")
        # Explicitly forbid contents, code, artifacts or mutation endpoints.
        if any(x in path for x in ("/contents/", "/git/", "/zipball", "/tarball",
                                   "/artifacts", "/dispatches", "/rerun", "/cancel")):
            raise ValueError("endpoint disallowed in public coordinator")
        req = urllib.request.Request(
            API_ROOT + path,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": VERSION,
                "User-Agent": "ziwuxilv-public-runner-coordinator/1.0",
            },
            method="GET",
        )
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    result = json.load(resp)
                if not isinstance(result, dict):
                    raise ValueError("invalid GitHub result type")
                return result
            except Exception as exc:
                if attempt or not retryable_get_error(exc):
                    raise
                time.sleep(0.35)

def account_usage(account: str, spec: dict, env: dict, *, now=None) -> dict:
    token = env.get(spec["billingSecret"], "")
    result = {"owner": account, "accountType": spec["kind"],
              "read": "secret_missing" if not token else "unknown",
              "status": "unknown", "independentlyVerified": False}
    if not token:
        return result
    try:
        instant = datetime.now(timezone.utc) if now is None else now
        if instant.tzinfo is None:
            raise ValueError("ambiguous billing clock")
        instant = instant.astimezone(timezone.utc)
        query = f"?product=Actions&year={instant.year}&month={instant.month}"
        if spec["kind"] == "user":
            path = f"/users/{account}/settings/billing/usage/summary" + query
        elif spec["kind"] == "organization":
            path = f"/organizations/{account}/settings/billing/usage/summary" + query
        else:
            raise ValueError("unsupported account kind")
        data = GitHubReadOnly(token).get(path)
        period = data.get("timePeriod")
        if (not isinstance(period, dict) or type(period.get("year")) is not int
                or type(period.get("month")) is not int
                or period["year"] != instant.year or period["month"] != instant.month):
            raise ValueError("billing period not confirmed")
        items = data.get("usageItems")
        if not isinstance(items, list):
            raise ValueError("missing usageItems")
        amounts = {}
        for item in items:
            if not isinstance(item, dict) or str(item.get("product", "")).lower() != "actions":
                continue
            sku, unit = str(item.get("sku", "")), str(item.get("unitType", ""))
            if unit.lower() != "minutes" or not sku.lower().startswith("actions_"):
                continue
            value = item.get("grossQuantity")
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                amounts[sku[:48]] = round(amounts.get(sku[:48], 0) + value, 3)
        result.update(read="readable", minuteUsageBySku=amounts,
                      period=instant.strftime("%Y-%m"), observedAt=instant.isoformat(),
                      reportingPeriodVerified=True,
                      note="Usage is not free allowance, remaining balance, or dispatch eligibility")
        from scheduler.allowance_usage import probe
        result["allowanceEstimate"] = probe(
            account, spec, env, instant, reader_factory=GitHubReadOnly)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError,
            ValueError, KeyError, TypeError) as exc:
        result["read"] = safe_error(exc)
    return result

def runner_for_repo(repo: str, expected_name: str | None, spec: dict, env: dict) -> dict:
    status = {"name": expected_name, "status": "unknown", "busy": None,
              "labelsVerified": False, "read": "not_applicable"}
    if not expected_name:
        return status
    token = env.get(spec["runnerSecret"], "")
    if not token:
        status["read"] = "secret_missing"
        return status
    try:
        data = GitHubReadOnly(token).get(f"/repos/{repo}/actions/runners?per_page=100")
        runners = data.get("runners")
        if not isinstance(runners, list):
            raise ValueError("runners list missing")
        for runner in runners:
            if isinstance(runner, dict) and runner.get("name") == expected_name:
                labels = {item.get("name") for item in runner.get("labels", [])
                          if isinstance(item, dict)}
                required = {"self-hosted", "Windows", "X64"}
                if expected_name == "ziwuxilv-sign-win":
                    required.add("ziwuxilv-signing")
                status.update(read="readable", status=runner.get("status", "unknown"),
                              busy=runner.get("busy"),
                              labelsVerified=required.issubset(labels))
                return status
        status.update(read="readable", status="not_registered")
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError,
            ValueError, KeyError, TypeError) as exc:
        status["read"] = safe_error(exc)
    return status

ACTIVE_RUN_STATES = ("queued", "in_progress", "waiting", "pending", "requested")


# GitHub accepted this dispatch but never created a job; force-cancel returned
# HTTP 409 ("not been queued yet"). Test main now uses a separate concurrency
# group. Only this audited, immutable old request can be excluded; any evidence
# of execution, another queued run, changed identity, or unavailable metadata
# must retain the original fail-closed behavior.
_ORPHANED_ANDROID_HOSTED_RUN = {
    "id": 47899684783,
    "workflow_id": 387749996,
    "run_number": 106,
    "head_sha": "1c1f2dad79390859291660af2b41e02a47605ca5",
    "head_branch": "main",
    "path": ".github/workflows/android-cloud-verified.yml",
    "event": "workflow_dispatch",
    "run_attempt": 1,
    "status": "queued",
    "conclusion": None,
    "created_at": "2026-12-07T19:13:47Z",
    "updated_at": "2026-12-07T19:13:47Z",
}


def _matches_orphaned_android_run(row):
    return (isinstance(row, dict)
            and all(key in row and type(row[key]) is type(value)
                    and row[key] == value
                    for key, value in _ORPHANED_ANDROID_HOSTED_RUN.items()))


def _confirmed_orphaned_android_run(reader, repo, workflow, event, status, count, rows):
    if not (repo == "anwpustudent-lab/Test"
            and workflow == "android-cloud-verified.yml"
            and event is None and status == "queued" and count == 1
            and len(rows) == 1 and _matches_orphaned_android_run(rows[0])):
        return False
    path = f"/repos/{repo}/actions/runs/{_ORPHANED_ANDROID_HOSTED_RUN['id']}"
    if not _matches_orphaned_android_run(reader.get(path)):
        return False
    jobs = reader.get(path + "/jobs?filter=all&per_page=100")
    if not (type(jobs.get("total_count")) is int
            and jobs["total_count"] == 0 and jobs.get("jobs") == []):
        return False
    # Re-read the run after checking all job attempts; do not trust a cached
    # queued list if the run has changed or a rerun has started.
    return _matches_orphaned_android_run(reader.get(path))



def existing_attempt(repo: str, workflow: str | None, spec: dict, env: dict,
                     *, event: str | None = None,
                     reader_factory=GitHubReadOnly) -> dict:
    """Query ALL active statuses explicitly; never infer absence from newest N runs.

    GitHub's unfiltered list only returns the newest page, so an older stalled
    run can be missed. Any one failed/malformed filtered query means UNKNOWN
    and fails closed. Public output contains status only, not private run IDs.
    """
    result = {"status": "unknown", "read": "not_configured",
              "matchingTaskVerified": False}
    if not workflow:
        return result
    # Only a specific known GitHub event is accepted as a filter.
    if event not in (None, "workflow_dispatch"):
        return result
    token = env.get(spec["actionsSecret"], "")
    if not token:
        result["read"] = "secret_missing"
        return result
    try:
        reader = reader_factory(token)
        for status in ACTIVE_RUN_STATES:
            path = (f"/repos/{repo}/actions/workflows/{workflow}/runs"
                    f"?status={status}" +
                    ("&event=workflow_dispatch" if event else "") +
                    "&per_page=1")
            record = reader.get(path)
            count = record.get("total_count")
            rows = record.get("workflow_runs")
            if type(count) is not int or count < 0 or not isinstance(rows, list):
                raise ValueError("untrusted_status_filtered_run_query")
            if count > 0:
                if not rows or not isinstance(rows[0], dict) or rows[0].get("status") != status:
                    raise ValueError("filtered_run_missing_confirmed_status")
                if event and rows[0].get("event") != event:
                    raise ValueError("filtered_run_event_unverified")
                if _confirmed_orphaned_android_run(
                        reader, repo, workflow, event, status, count, rows):
                    # Continue checking the other four active states.
                    continue
                result.update(read="readable", status="active")
                return result
            if rows:
                raise ValueError("zero_count_but_runs_returned")
        result.update(read="readable", status="no_active_run")
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError,
            ValueError, KeyError, TypeError) as exc:
        result.update(read=safe_error(exc), status="unknown")
    return result
