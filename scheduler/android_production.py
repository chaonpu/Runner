"""Manual, fail-closed Android production build/sign coordinator.

Runs in the public Runner repository. Only private workflow METADATA is read:
no Test source, signing key, unsigned APK, signed APK or private log is fetched.
Each dispatch is immediately bound to GitHub's exact returned run ID.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import json
import os
import re
import time
import urllib.error
import urllib.request

from scheduler.probes import existing_attempt, runner_for_repo, account_usage
from scheduler.android_route import choose as choose_route, workflow as workflow_for, artifact as artifact_for, HOSTED_WORKFLOW
from scheduler.policies import hosted_capacity

RUNNER = "chaonpu/Runner"
TEST = "anwpustudent-lab/Test"
SIGNER = "chaonpu/ziwuxilv-android"
TEST_WORKFLOW = "test-self-hosted.yml"
SIGN_WORKFLOW = "windows-signing-verified-handoff.yml"
CLOUD_SIGN_WORKFLOW = "cloud-signing-verified-handoff.yml"
STATE_PATH = "state/android-production.json"
CONFIG_PATH = "config/repositories.json"
SHA = re.compile(r"^[0-9a-f]{40}$")
RUN_ID = re.compile(r"^[1-9][0-9]*$")
PHASES = {"reserved", "test_started", "test_retry_reserved", "test_verified",
          "signer_reserved", "signer_started", "signer_retry_reserved", "signed_verified"}
POLL_SECONDS = 30
MAX_WAIT_SECONDS = 3 * 60 * 60
# GitHub may return a transient 404 just after workflow_dispatch returns its run ID.
# Only the first read of that exact recorded run may be retried.
INITIAL_RUN_404_RETRIES = 4


class Hold(Exception):
    """A human must inspect the original attempt before any new dispatch."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def require(ok, reason):
    if not ok:
        raise Hold(reason)


def api(token, repo, path, *, method="GET", payload=None):
    require(repo in (RUNNER, TEST, SIGNER), "repository_not_allowlisted")
    require(bool(token), "credential_missing")
    require(re.fullmatch(r"/[A-Za-z0-9_./?=&-]+", path) is not None
            and ".." not in path and "//" not in path,
            "unsafe_api_path")
    data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    req = urllib.request.Request(
        "https://api.github.com/repos/" + repo + path,
        data=data, method=method,
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2026-03-10",
                 "Content-Type": "application/json",
                 "Cache-Control": "no-cache",
                 "User-Agent": "ziwuxilv-android-controlled-coordinator/1.0"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as response:
            raw = response.read(2_000_001)
        require(len(raw) <= 2_000_000, "response_too_large")
        value = json.loads(raw) if raw else {}
        require(isinstance(value, dict), "invalid_api_response")
        return value
    except urllib.error.HTTPError as exc:
        # No response body, URL, header, token or private metadata is logged.
        # This remains a hard stop (POSTs are never blindly retried).
        kind = ("runner_state" if "/actions/runners" in path else
                "workflow_state" if "/actions/workflows/" in path else
                "run_state" if "/actions/runs/" in path else
                "source_head" if path == "/branches/main" else
                "registry" if path.startswith("/contents/") else
                "other")
        raise Hold(f"github_http_{exc.code}_{repo.split('/')[0]}_{kind}_no_retry") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise Hold("github_network_or_schema_unknown_no_retry") from None


def json_file(token, path):
    # A branch-name Contents response can lag immediately after a successful
    # CAS write. Resolve main first and read its immutable commit, so a confirmed
    # reservation and the next transition cannot observe different cached main.
    head = api(token, RUNNER, "/git/ref/heads/main")
    reference = head.get("object")
    require(isinstance(reference, dict), "state_branch_reference_invalid")
    commit = reference.get("sha")
    require(head.get("ref") == "refs/heads/main"
            and reference.get("type") == "commit"
            and isinstance(commit, str) and bool(SHA.fullmatch(commit)),
            "state_branch_reference_invalid")
    item = api(token, RUNNER, "/contents/" + path + "?ref=" + commit)
    require(item.get("type") == "file"
            and re.fullmatch(r"[0-9a-f]{40}", str(item.get("sha", "")))
            and item.get("encoding") == "base64",
            "state_document_invalid")
    try:
        data = json.loads(base64.b64decode(item["content"]).decode("utf-8"))
    except (KeyError, ValueError, UnicodeError):
        raise Hold("state_document_invalid") from None
    require(isinstance(data, dict), "state_document_invalid")
    return data, item["sha"]


def put_state(public_token, source, phase, *, test_run_id=None, signing_run_id=None, signing_route=None, verified_test_retry=False):
    """Optimistic-SHA write. A conflict is never silently retried."""
    require(bool(SHA.fullmatch(source)) and phase in PHASES, "invalid_state_transition")
    record, blob = json_file(public_token, STATE_PATH)
    require(record.get("version") == 1 and isinstance(record.get("builds"), dict),
            "state_schema_invalid")
    entry = record["builds"].get(source)
    require(isinstance(entry, dict) and entry.get("phase") in PHASES,
            "reservation_missing")
    previous = entry["phase"]
    allowed = {
        "reserved": {"test_started"},
        "test_started": {"test_verified"},
        "test_retry_reserved": {"test_started"},
        "test_verified": {"signer_reserved"},
        "signer_reserved": {"signer_started"},
        "signer_started": {"signed_verified", "signer_retry_reserved"},
        "signer_retry_reserved": {"signer_started"},
        "signed_verified": set(),
    }
    require(phase in allowed[previous], "state_transition_not_allowed")
    if test_run_id is not None:
        require(type(test_run_id) is int and test_run_id > 0, "invalid_test_run_id")
        require(previous == "test_retry_reserved" or entry.get("testRunId") in (None, test_run_id), "test_run_binding_mismatch")
        entry["testRunId"] = test_run_id
    if signing_run_id is not None:
        require(type(signing_run_id) is int and signing_run_id > 0, "invalid_sign_run_id")
        if previous == "signer_retry_reserved":
            recovery = entry.get("signingPrekeyRecovery")
            require(phase == "signer_started" and isinstance(recovery, dict)
                    and recovery.get("oldSigningRunId") == entry.get("signingRunId")
                    and recovery.get("recoveryCount") == 1
                    and signing_run_id != entry.get("signingRunId"),
                    "signer_prekey_recovery_binding_invalid")
        else:
            require(entry.get("signingRunId") in (None, signing_run_id),
                    "sign_run_binding_mismatch")
        entry["signingRunId"] = signing_run_id
    if signing_route is not None:
        require(phase == "signer_reserved" and signing_route in ("windows", "cloud")
                and not entry.get("signingRoute"), "signing_route_change_forbidden")
        entry["signingRoute"] = signing_route
    if verified_test_retry:
        failure = entry.get("lastFailure")
        require(previous == "test_started" and phase == "test_verified"
                and entry.get("route") == "windows"
                and isinstance(failure, dict)
                and failure.get("stage") == "test"
                and failure.get("runId") == entry.get("testRunId")
                and failure.get("code") == "android_test_private_handoff_failed_manual_review"
                and not entry.get("verifiedTestRetry"),
                "test_retry_reconciliation_not_eligible")
        entry["verifiedTestRetry"] = {
            "testRunId": entry["testRunId"],
            "originalAttempt": 1,
            "successfulAttempt": 2,
            "originalFailure": failure["code"],
            "method": "same_run_isolated_private_handoff_retry",
        }
        entry.pop("lastFailure", None)
    entry["phase"] = phase
    entry["updatedAt"] = datetime.now(timezone.utc).isoformat()
    body = {"message": "Track verified Android build/sign stage",
            "content": base64.b64encode((json.dumps(record, indent=2, sort_keys=True) + "\n").encode()).decode(),
            "sha": blob, "branch": "main"}
    result = api(public_token, RUNNER, "/contents/" + STATE_PATH,
                 method="PUT", payload=body)
    require(bool(result.get("commit", {}).get("sha")), "state_write_unknown")


def reserve(public_token, source, route="windows", *, live_smoke=False):
    record, blob = json_file(public_token, STATE_PATH)
    require(record.get("version") == 1 and isinstance(record.get("builds"), dict),
            "state_schema_invalid")
    require(source not in record["builds"], "source_already_registered_no_redispatch")
    require(route in ("hosted", "windows"), "unknown_android_route")
    record["builds"][source] = {
        "route": route,
        "liveSmoke": live_smoke,
        "phase": "reserved",
        "sourceSha": source,
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }
    body = {"message": "Reserve one immutable Android source build",
            "content": base64.b64encode((json.dumps(record, indent=2, sort_keys=True) + "\n").encode()).decode(),
            "sha": blob, "branch": "main"}
    result = api(public_token, RUNNER, "/contents/" + STATE_PATH,
                 method="PUT", payload=body)
    require(bool(result.get("commit", {}).get("sha")), "reservation_unknown_no_redispatch")


def current_source(tokens):
    """Read only branch SHA using an authorized Test Contents:read credential.

    Actions:write alone is not Contents:read. Do not skip exact SHA pinning.
    Only permission-denied read attempts can fall back to another configured token.
    """
    seen = set()
    for token in tokens:
        if not token or token in seen:
            continue
        seen.add(token)
        try:
            result = api(token, TEST, "/branches/main")
        except Hold as exc:
            if str(exc) in ("github_http_401_anwpustudent-lab_source_head_no_retry",
                            "github_http_403_anwpustudent-lab_source_head_no_retry",
                            "github_http_404_anwpustudent-lab_source_head_no_retry"):
                continue
            raise
        source = result.get("commit", {}).get("sha")
        require(isinstance(source, str) and SHA.fullmatch(source),
                "test_main_sha_unavailable")
        return source
    raise Hold("test_main_contents_read_permission_missing")


def check_idle(repo, workflow, account, env):
    # Test uses one workflow for push-only chart regressions AND manual builds.
    # A queued chart regression is not an APK build; do not conflate them.
    # All five active statuses are still checked, but only for manual Test jobs.
    event = "workflow_dispatch" if repo == TEST and workflow == TEST_WORKFLOW else None
    record = existing_attempt(repo, workflow, account, env, event=event)
    require(record.get("status") == "no_active_run",
            "active_or_unknown_private_workflow_no_dispatch")


def runner_account(repo, account, env):
    """Prefer a Test-only Administration:read token if configured."""
    if repo == TEST and env.get("TEST_RUNNER_READ_TOKEN"):
        return {**account, "runnerSecret": "TEST_RUNNER_READ_TOKEN"}
    return account


def runner_ready(repo, name, account, env, *, wait_if_busy=False, busy_wait_seconds=2700):
    """Fail closed for anything except a verified online runner temporarily busy.

    New Windows Test dispatch may wait a bounded interval while the same runner
    finishes a push-only chart validation or source preflight. Never turn an
    offline/unknown/permission failure into a retry, or reserve a build while busy.
    """
    require(type(wait_if_busy) is bool and type(busy_wait_seconds) is int
            and 0 <= busy_wait_seconds <= 2700, "runner_wait_policy_invalid")
    deadline = time.monotonic() + busy_wait_seconds if wait_if_busy else None
    waiting_reported = False
    while True:
        r = runner_for_repo(repo, name, runner_account(repo, account, env), env)
        ready = (r.get("read") == "readable" and r.get("status") == "online"
                 and r.get("busy") is False and r.get("labelsVerified") is True)
        reason = ("state_unreadable" if r.get("read") != "readable" else
                  "not_registered" if r.get("status") == "not_registered" else
                  "offline" if r.get("status") == "offline" else
                  "status_unknown" if r.get("status") != "online" else
                  "labels_mismatch" if r.get("labelsVerified") is not True else
                  "busy" if r.get("busy") is True else
                  "busy_state_unknown" if r.get("busy") is not False else "ready")
        if wait_if_busy and reason == "busy":
            remaining = deadline - time.monotonic()
            if remaining > 0:
                if not waiting_reported:
                    record_public(None, "runner_busy_bounded_wait",
                                  repository=repo, runnerName=name,
                                  maxWaitSeconds=busy_wait_seconds,
                                  dispatches=0, reservations=0)
                    waiting_reported = True
                time.sleep(min(POLL_SECONDS, remaining))
                continue
            record_public(None, "runner_readiness", repository=repo, runnerName=name,
                          ready=False, reason="busy_timeout", probe={
                              "read": r.get("read"), "status": r.get("status"),
                              "busy": r.get("busy"), "labelsVerified": r.get("labelsVerified")})
            raise Hold("private_test_runner_busy_timeout_no_dispatch")
        record_public(None, "runner_readiness", repository=repo, runnerName=name,
                      ready=ready, reason=reason, probe={
                          "read": r.get("read"), "status": r.get("status"),
                          "busy": r.get("busy"), "labelsVerified": r.get("labelsVerified")})
        return ready


def dispatch(token, repo, workflow, inputs):
    path = "/actions/workflows/" + workflow + "/dispatches"
    require((repo, workflow) in ((TEST, TEST_WORKFLOW), (TEST, HOSTED_WORKFLOW), (SIGNER, SIGN_WORKFLOW), (SIGNER, CLOUD_SIGN_WORKFLOW)),
            "dispatch_target_not_allowlisted")
    response = api(token, repo, path, method="POST",
                   payload={"ref": "main", "return_run_details": True, "inputs": inputs})
    rid = response.get("workflow_run_id")
    require(type(rid) is int and rid > 0, "dispatch_run_id_unknown_no_redispatch")
    return rid


def validate_run(item, repo, workflow, rid, source=None):
    """Reject different workflow, branch, SHA, attempts or trigger."""
    require(isinstance(item, dict) and item.get("id") == rid
            and isinstance(item.get("repository"), dict)
            and item["repository"].get("full_name") == repo
            and item.get("event") == "workflow_dispatch"
            and item.get("head_branch") == "main"
            and item.get("run_attempt") == 1
            and item.get("path", "").split("@")[0] == ".github/workflows/" + workflow,
            "run_origin_mismatch")
    if source is not None:
        require(item.get("head_sha") == source, "source_moved_during_dispatch")


def verify_completed_test_handoff_retry(token, workflow, rid, source, expected_runner):
    """Explicit resume: attest a SAME-RUN Windows Test handoff-only retry.

    Only an original attempt-1 failure isolated to private Release publishing
    followed by a fully successful attempt 2 can advance. Do not accept a new
    run ID, hosted rerun, attempt 3, compilation/test failure or partial asset.
    No workflow dispatch or publication happens in this verifier.
    """
    require(workflow == TEST_WORKFLOW and type(rid) is int and rid > 0
            and isinstance(source, str) and SHA.fullmatch(source),
            "test_retry_origin_invalid")
    latest = api(token, TEST, f"/actions/runs/{rid}")
    require(type(latest.get("run_attempt")) is int
            and latest["run_attempt"] == 2
            and latest.get("status") == "completed"
            and latest.get("conclusion") == "success",
            "test_retry_requires_completed_second_attempt")
    validate_run(dict(latest, run_attempt=1), TEST, workflow, rid, source)
    original = api(token, TEST, f"/actions/runs/{rid}/attempts/1")
    validate_run(original, TEST, workflow, rid, source)
    require(original.get("status") == "completed"
            and original.get("conclusion") == "failure",
            "test_retry_original_must_fail")

    publish = "Publish verified Test handoff to PRIVATE Release Assets (not Actions Artifact)"
    required = (
        "Verify exact checked out commit",
        "Build unsigned Release APK on Windows",
        "Verify release version and Test source guardrails",
        "Run unit tests, release lint and debug APK build",
        "Verify release and debug notification manifests",
        "Prepare private verified Windows signing handoff",
        "Verify private Release transport policy",
        publish,
    )
    for attempt, conclusion in ((1, "failure"), (2, "success")):
        result = api(token, TEST, f"/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100")
        jobs = result.get("jobs")
        require(result.get("total_count") == 2 and isinstance(jobs, list)
                and len(jobs) == 2 and all(isinstance(x, dict) for x in jobs),
                "test_retry_jobs_incomplete")
        builds = [x for x in jobs if x.get("name") == "test"]
        companions = [x for x in jobs if x.get("name") ==
                      "Verify private Release handoff idempotence (no APK)"]
        require(len(builds) == 1 and len(companions) == 1
                and companions[0].get("conclusion") == "skipped"
                and companions[0].get("steps") in (None, []),
                "test_retry_job_set_invalid")
        job = builds[0]
        require(job.get("run_id") == rid and job.get("run_attempt") == attempt
                and job.get("runner_name") == expected_runner
                and job.get("status") == "completed"
                and job.get("conclusion") == conclusion
                and isinstance(job.get("steps"), list),
                "test_retry_runner_or_job_invalid")
        steps = job["steps"]
        require(all(isinstance(x, dict) and isinstance(x.get("name"), str)
                    for x in steps), "test_retry_steps_invalid")
        names = [x["name"] for x in steps]
        require(len(names) == len(set(names))
                and all(names.count(name) == 1 for name in required),
                "test_retry_critical_steps_ambiguous")
        results = {x["name"]: x.get("conclusion") for x in steps}
        require(all(results[name] == "success" for name in required[:-1]),
                "test_retry_compilation_or_checks_unverified")
        require(results[publish] == ("failure" if attempt == 1 else "success")
                and [x["name"] for x in steps if x.get("conclusion") == "failure"]
                == ([publish] if attempt == 1 else []),
                "test_retry_not_isolated_handoff_failure")
    # A newly started third attempt or changed conclusion revokes this proof.
    require(api(token, TEST, f"/actions/runs/{rid}") == latest,
            "test_retry_changed_during_verification")
    return True


def registered_test_handoff_retry(entry, rid):
    """A previously persisted retry proof must name this exact Test Run."""
    proof = entry.get("verifiedTestRetry")
    if proof is None:
        return False
    require(isinstance(proof, dict)
            and proof == {
                "testRunId": rid,
                "originalAttempt": 1,
                "successfulAttempt": 2,
                "originalFailure": "android_test_private_handoff_failed_manual_review",
                "method": "same_run_isolated_private_handoff_retry",
            }
            and entry.get("route") == "windows"
            and entry.get("liveSmoke") is False
            and ("lastFailure" not in entry or
                 (isinstance(entry.get("lastFailure"), dict)
                  and entry["lastFailure"].get("stage") == "signer"
                  and entry["lastFailure"].get("runId") == entry.get("signingRunId"))),
            "test_retry_recorded_proof_invalid")
    return True


def verify_cloud_signer_prekey_failure(token, signer_run_id):
    """Only an original hosted signer that stopped before any key usage qualifies."""
    require(type(signer_run_id) is int and signer_run_id > 0,
            "signer_prekey_run_id_invalid")
    original = api(token, SIGNER, "/actions/runs/" + str(signer_run_id))
    validate_run(original, SIGNER, CLOUD_SIGN_WORKFLOW, signer_run_id)
    require(original.get("status") == "completed"
            and original.get("conclusion") == "failure",
            "signer_prekey_original_not_failed")
    response = api(token, SIGNER,
                   f"/actions/runs/{signer_run_id}/attempts/1/jobs?per_page=100")
    jobs = response.get("jobs")
    require(response.get("total_count") == 1
            and isinstance(jobs, list) and len(jobs) == 1
            and isinstance(jobs[0], dict), "signer_prekey_jobs_ambiguous")
    job = jobs[0]
    labels = job.get("labels")
    require(job.get("run_id") == signer_run_id
            and job.get("run_attempt") == 1
            and job.get("name") ==
                "Verify Test handoff and sign exact APK on trusted hosted runner"
            and job.get("conclusion") == "failure"
            and job.get("status") == "completed"
            and isinstance(labels, list) and "ubuntu-24.04" in labels
            and "self-hosted" not in labels
            and isinstance(job.get("steps"), list),
            "signer_prekey_hosted_job_invalid")
    steps = job["steps"]
    require(all(isinstance(x, dict) and isinstance(x.get("name"), str)
                for x in steps), "signer_prekey_step_schema_invalid")
    names = [x["name"] for x in steps]
    require(len(names) == len(set(names)), "signer_prekey_duplicate_steps")
    expected_good = (
        "Checkout private signing policy only",
        "Verify immutable private signing policy SHA",
        "Run actions/setup-java@v4",
        "Verify signing policy tests and install Android build-tools",
    )
    failed = "Verify exact Test run and download only approved private handoff"
    guarded = (
        "Independently verify exact source archive, tests, lint and unsigned APK",
        "Restore signing key in trusted ephemeral signer only",
        "Sign verified unsigned APK without executing Test source",
        "Verify exact production certificate, APK package/version and SHA",
        "Build verified private release candidate metadata (no publication)",
        "Verify private Release transport policy",
        "Publish verified signed APK to PRIVATE Release Assets (not Actions Artifact)",
    )
    require(all(names.count(n) == 1 for n in expected_good + (failed,) + guarded),
            "signer_prekey_critical_steps_missing")
    results = {x["name"]: x.get("conclusion") for x in steps}
    require(all(results[n] == "success" for n in expected_good)
            and results[failed] == "failure"
            and all(results[n] == "skipped" for n in guarded)
            and [x["name"] for x in steps if x.get("conclusion") == "failure"]
                == [failed],
            "signer_prekey_boundary_not_proven")
    require(api(token, SIGNER, "/actions/runs/" + str(signer_run_id)) == original,
            "signer_prekey_original_changed")
    return True


def prekey_test_origin(entry):
    """A new signer must reuse an already verified, exactly registered Test run.

    The original Windows handoff-only retry contract is unchanged. The normal
    hosted route is separately limited to first-attempt success, with no live
    validation recovery or Windows retry proof borrowed from another route.
    """
    rid = entry.get("testRunId")
    require(type(rid) is int and rid > 0 and entry.get("liveSmoke") is False,
            "signer_prekey_test_origin_invalid")
    if entry.get("route") == "hosted":
        require("verifiedTestRetry" not in entry,
                "signer_prekey_hosted_retry_proof_forbidden")
        return "hosted"
    require(entry.get("route") == "windows"
            and registered_test_handoff_retry(entry, rid),
            "signer_prekey_requires_attested_test_retry")
    return "windows"


def verify_prekey_hosted_test(token, rid, source):
    """Independently re-attest the original standard hosted Test before dispatch."""
    require(type(rid) is int and rid > 0 and isinstance(source, str)
            and SHA.fullmatch(source), "signer_prekey_hosted_test_input_invalid")
    root = f"/actions/runs/{rid}"
    original = api(token, TEST, root)
    validate_run(original, TEST, HOSTED_WORKFLOW, rid, source)
    require(type(original.get("run_attempt")) is int
            and original.get("status") == "completed"
            and original.get("conclusion") == "success",
            "signer_prekey_hosted_test_not_successful")
    payload = api(token, TEST, root + "/attempts/1/jobs?per_page=100")
    jobs = payload.get("jobs")
    require(payload.get("total_count") == 1 and isinstance(jobs, list)
            and len(jobs) == 1 and isinstance(jobs[0], dict),
            "signer_prekey_hosted_test_jobs_invalid")
    job = jobs[0]
    require(job.get("name") == "Build and verify immutable Test source on standard hosted Linux"
            and job.get("run_id") == rid and job.get("run_attempt") == 1
            and job.get("head_sha") == source
            and job.get("runner_group_name") == "GitHub Actions"
            and job.get("labels") == ["ubuntu-24.04"]
            and job.get("status") == "completed" and job.get("conclusion") == "success",
            "signer_prekey_hosted_test_runner_invalid")
    steps = job.get("steps")
    require(isinstance(steps, list) and all(isinstance(s, dict)
            and isinstance(s.get("name"), str) for s in steps),
            "signer_prekey_hosted_test_steps_invalid")
    critical = (
        "Check out Test source without stored credentials",
        "Verify exact Test source commit and no signing secrets",
        "Set up Android JDK 17",
        "Ensure Android platform 37 and build tools are present",
        "Verify source version, Android policy, and notification checks",
        "Test live chart evidence verifier",
        "Clear prior test reports before validation",
        "Run unit tests, release lint, and build unsigned and debug APKs",
        "Prepare immutable signed-chain compatible Test handoff",
        "Verify private Release transport policy",
        "Publish verified Test handoff to PRIVATE Release Assets (not Actions Artifact)",
    )
    names = [s["name"] for s in steps]
    by_name = {s["name"]: s for s in steps}
    require(len(names) == len(set(names))
            and all(name in by_name and by_name[name].get("status") == "completed"
                    and by_name[name].get("conclusion") == "success" for name in critical)
            and all(s.get("conclusion") in ("success", "skipped") for s in steps),
            "signer_prekey_hosted_test_critical_steps_invalid")
    require(api(token, TEST, root) == original,
            "signer_prekey_hosted_test_changed")
    return True


def reserve_signer_prekey_recovery(token, source, entry):
    """One immutable recovery reservation before ANY new signer dispatch."""
    state, blob = json_file(token, STATE_PATH)
    require(state.get("version") == 1 and isinstance(state.get("builds"), dict)
            and state["builds"].get(source) == entry,
            "signer_prekey_state_changed")
    row = state["builds"][source]
    failure = row.get("lastFailure")
    require(row.get("phase") == "signer_started"
            and row.get("sourceSha") == source
            and row.get("signingRoute") == "cloud"
            and not row.get("signingPrekeyRecovery")
            and type(row.get("signingRunId")) is int and row["signingRunId"] > 0
            and prekey_test_origin(row) in ("windows", "hosted")
            and isinstance(failure, dict)
            and failure.get("stage") == "signer"
            and failure.get("runId") == row.get("signingRunId")
            and failure.get("code") ==
                "android_signer_setup_or_handoff_failed_manual_review",
            "signer_prekey_recovery_not_eligible")
    row["signingPrekeyRecovery"] = {
        "oldSigningRunId": row["signingRunId"],
        "originalFailure": dict(failure),
        "method": "explicit_prekey_failed_hosted_signer_new_policy",
        "recoveryCount": 1,
    }
    row["phase"] = "signer_retry_reserved"
    row.pop("lastFailure", None)
    row["updatedAt"] = datetime.now(timezone.utc).isoformat()
    payload = {"branch": "main", "sha": blob,
               "message": "Reserve one reviewed pre-key cloud signer recovery",
               "content": base64.b64encode((
                   json.dumps(state, indent=2, sort_keys=True) + "\n"
               ).encode()).decode()}
    saved = api(token, RUNNER, "/contents/" + STATE_PATH,
                method="PUT", payload=payload)
    require(bool(saved.get("commit", {}).get("sha")),
            "signer_prekey_reservation_uncertain")
    confirmed, _ = json_file(token, STATE_PATH)
    require(confirmed == state, "signer_prekey_reservation_unconfirmed")


def verify_completed_signer_retry(token, workflow, rid, expected_runner):
    """Reconcile one finished rerun of the SAME Windows signer, without dispatch.

    This is only called by explicit resume. Attempt one must have stopped at
    verified network preflight OR exact private Test Release download, before
    any signing key was accessed. Test reruns, cloud reruns, third attempts and
    signing failures stay blocked.
    """
    latest = api(token, SIGNER, "/actions/runs/" + str(rid))
    if latest.get("run_attempt") == 1:
        validate_run(latest, SIGNER, workflow, rid)
        return False
    require(workflow == SIGN_WORKFLOW and type(latest.get("run_attempt")) is int
            and latest["run_attempt"] == 2
            and latest.get("status") == "completed"
            and latest.get("conclusion") == "success",
            "signer_retry_not_completed_second_attempt")
    # Preserve every origin check; only the separately proven attempt may differ.
    validate_run(dict(latest, run_attempt=1), SIGNER, workflow, rid)
    require(isinstance(latest.get("head_sha"), str)
            and SHA.fullmatch(latest["head_sha"]), "signer_retry_policy_sha_invalid")
    prior = api(token, SIGNER, f"/actions/runs/{rid}/attempts/1")
    validate_run(prior, SIGNER, workflow, rid, latest["head_sha"])
    require(prior.get("status") == "completed" and prior.get("conclusion") == "failure",
            "signer_retry_original_not_failure")
    guarded = (
        "Download exact successful private Test run handoff",
        "Verify SHA, source archive, tests, lint and release policy",
        "Restore signing material only after private verification",
        "Sign already-tested unsigned APK without executing Test code",
        "Verify certificate, package, version and signed APK digest",
        "Prepare private release candidate metadata (does not publish)",
        "Publish verified signed APK to PRIVATE Release Assets (not Actions Artifact)",
    )
    for attempt, conclusion in ((1, "failure"), (2, "success")):
        response = api(token, SIGNER,
                       f"/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100")
        jobs = response.get("jobs")
        require(response.get("total_count") == 1 and isinstance(jobs, list)
                and len(jobs) == 1 and isinstance(jobs[0], dict),
                "signer_retry_jobs_incomplete")
        job = jobs[0]
        require(job.get("run_id") == rid and job.get("run_attempt") == attempt
                and job.get("runner_name") == expected_runner
                and job.get("status") == "completed"
                and job.get("conclusion") == conclusion
                and isinstance(job.get("steps"), list),
                "signer_retry_execution_mismatch")
        steps = job["steps"]
        names = [s.get("name") for s in steps if isinstance(s, dict)]
        preflight = "NETWORK_TRANSIENT_PREFLIGHT - verify and export GitHub HTTPS Git route"
        require(len(names) == len(steps)
                and all(names.count(name) == 1 for name in guarded + (preflight,)),
                "signer_retry_steps_ambiguous")
        results = {s["name"]: s.get("conclusion") for s in steps}
        if attempt == 1:
            # A 403 fetching an exact private Release is a pre-key handoff failure.
            # Permit one SAME-RUN rerun only when the remaining security-critical
            # steps are explicitly skipped; never infer this from error text.
            stopped_at_network = (results.get(preflight) == "failure"
                                  and all(results.get(name) == "skipped"
                                          for name in guarded))
            stopped_at_handoff = (
                results.get(preflight) == "success"
                and results.get(guarded[0]) == "failure"
                and all(results.get(name) == "skipped" for name in guarded[1:])
            )
            require(stopped_at_network or stopped_at_handoff,
                    "signer_retry_preflight_or_signing_proof_missing")
        else:
            require(results.get(preflight) == "success"
                    and all(results.get(name) == "success" for name in guarded),
                    "signer_retry_preflight_or_signing_proof_missing")
    # Do not accept evidence if another rerun started during reconciliation.
    confirmed = api(token, SIGNER, "/actions/runs/" + str(rid))
    require(confirmed == latest, "signer_retry_changed_during_verification")
    return True


def wait_run(token, repo, workflow, rid, source=None):
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    initial_404s = 0
    origin_verified = False
    while time.monotonic() < deadline:
        try:
            # This is a read of the original dispatch-returned ID, never a
            # lookup by "latest" run and never another workflow dispatch.
            item = api(token, repo, "/actions/runs/" + str(rid))
        except Hold as exc:
            # The run-details endpoint can lag a successful dispatch. Retry
            # only its initial 404 (not 401/403, network errors or mismatched
            # metadata), and preserve the original failure if it persists.
            not_visible = f"github_http_404_{repo.split('/')[0]}_run_state_no_retry"
            if (not origin_verified and str(exc) == not_visible
                    and initial_404s < INITIAL_RUN_404_RETRIES):
                initial_404s += 1
                time.sleep(min(2 ** initial_404s, 8))
                continue
            raise
        validate_run(item, repo, workflow, rid, source)
        origin_verified = True
        if item.get("status") == "completed":
            conclusion = item.get("conclusion")
            if conclusion == "cancelled":
                # A cancelled Test/Signer run is NOT a compile, lint or
                # Release transport failure. Do not infer who cancelled it.
                raise Hold("private_workflow_cancelled_manual_review")
            if conclusion != "success":
                raise Hold(classify_failed_run(token, repo, rid))
            return
        require(item.get("status") in ("queued", "waiting", "pending", "in_progress", "requested"),
                "unrecognized_run_state")
        time.sleep(POLL_SECONDS)
    raise Hold("run_deadline_original_id_must_be_reviewed")


def classify_failed_run(token, repo, rid):
    """Public step-name-only classification; never download private logs or artifacts."""
    require(repo in (TEST, SIGNER) and type(rid) is int and rid > 0,
            "failure_origin_invalid")
    value = api(token, repo, "/actions/runs/" + str(rid) + "/jobs?per_page=100")
    jobs, count = value.get("jobs"), value.get("total_count")
    require(type(count) is int and 0 < count <= 100
            and isinstance(jobs, list) and len(jobs) == count,
            "failure_steps_unavailable_no_retry")
    failures = [
        step.get("name", "") for job in jobs
        if isinstance(job, dict) and job.get("conclusion") == "failure"
        for step in (job.get("steps") or [])
        if isinstance(step, dict) and step.get("conclusion") == "failure"
        and isinstance(step.get("name"), str)
    ]
    # A self-hosted job which failed at GitHub's Set up job phase never
    # reached any project script. Do not call it a compile, test, or artifact
    # failure. It still needs manual Runner/backend inspection before retry.
    failed_jobs = [j for j in jobs if isinstance(j, dict)
                   and j.get("conclusion") == "failure"]
    if failed_jobs and all(
        isinstance(j.get("steps"), list) and j["steps"] and
        all(isinstance(step, dict) and step.get("name") == "Set up job"
            and step.get("conclusion") == "failure" for step in j["steps"])
        for j in failed_jobs
    ):
        return ("android_test_job_setup_failed_manual_review" if repo == TEST
                else "android_signer_job_setup_failed_manual_review")
    # A network code is trusted only when a dedicated failing diagnosis step
    # recorded it, not merely because actions/checkout or a download failed.
    if any(x.startswith(("NETWORK_TRANSIENT_PREFLIGHT",
                          "NETWORK_TRANSIENT_SOURCE_FETCH")) for x in failures):
        return "network_retry_exhausted_same_run_no_publication"
    if any(x.startswith("SOURCE_WORKTREE_FAILED") for x in failures):
        return "source_local_worktree_failed_manual_review"
    if any(x.startswith("SOURCE_CHECKOUT_UNVERIFIED") for x in failures):
        return "source_checkout_unverified_manual_review"
    if repo == TEST:
        if any(x.startswith("Verify live chart execution evidence") for x in failures):
            return "android_live_validation_failed_or_skipped"
        if any(x.startswith("Publish verified Test handoff to PRIVATE Release Assets")
               for x in failures):
            return "android_test_private_handoff_failed_manual_review"
        if any(x.startswith("Build unsigned Release APK") for x in failures):
            return "android_compile_failed_manual_review"
        if any(x.startswith(("Run unit tests", "Verify release and debug",
                             "Verify release version", "Verify Gradle wrapper")) for x in failures):
            return "android_tests_or_lint_failed_manual_review"
        return "android_test_or_artifact_failed_manual_review"
    if any(x.startswith("Sign already-tested unsigned APK") for x in failures):
        return "android_signing_failed_manual_review"
    if any(x.startswith("Verify certificate, package") for x in failures):
        return "android_signature_verification_failed_manual_review"
    return "android_signer_setup_or_handoff_failed_manual_review"


def record_failed_stage(public_token, source, stage, run_id, reason):
    """Durably record a SAFE error code without changing the release gate."""
    require(bool(SHA.fullmatch(source)) and stage in ("test", "signer")
            and type(run_id) is int and run_id > 0
            and bool(re.fullmatch(r"[a-z0-9_]{4,100}", reason)),
            "failure_record_invalid")
    state, blob = json_file(public_token, STATE_PATH)
    require(state.get("version") == 1 and isinstance(state.get("builds"), dict),
            "failure_state_invalid")
    row = state["builds"].get(source)
    phase = "test_started" if stage == "test" else "signer_started"
    field = "testRunId" if stage == "test" else "signingRunId"
    require(isinstance(row, dict) and row.get("sourceSha") == source
            and row.get("phase") == phase and row.get(field) == run_id,
            "failure_run_binding_mismatch")
    row["lastFailure"] = {
        "stage": stage, "code": reason, "runId": run_id,
        "recordedAt": datetime.now(timezone.utc).isoformat(),
    }
    body = {"message": "Record safe Android stage failure category",
            "content": base64.b64encode((
                json.dumps(state, indent=2, sort_keys=True) + "\n"
            ).encode()).decode(), "sha": blob, "branch": "main"}
    saved = api(public_token, RUNNER, "/contents/" + STATE_PATH,
                method="PUT", payload=body)
    require(bool(saved.get("commit", {}).get("sha")), "failure_state_write_unknown")


def wait_recorded(public_token, source, stage, private_token, repo, workflow,
                  run_id, pinned_sha=None):
    try:
        wait_run(private_token, repo, workflow, run_id, pinned_sha)
    except Hold as exc:
        reason = str(exc)
        written = False
        try:
            record_failed_stage(public_token, source, stage, run_id, reason)
            written = True
        except Hold:
            pass  # Preserve original failure; no signing/publication is authorized.
        record_public(source, stage + "_failed", runId=run_id,
                      failureClass=reason, failureRecorded=written,
                      publication="not_authorized")
        raise




def recover_independent_verified_test(public_token, test_token, source, entry,
                                      successful_run_id, env):
    """Explicit owner-approved reconciliation of an independently successful Test run.

    No failed run is reclassified as successful. Both run IDs remain on record,
    and the replacement must match the SAME source, approved workflow, one
    fully verified hosted job and exact private Release tag. The private signer
    will independently download and hash-check every byte before using a key.
    """
    require(type(successful_run_id) is int and successful_run_id > 0,
            "recovery_success_run_id_invalid")
    require(isinstance(entry, dict) and entry.get("phase") == "test_started"
            and entry.get("route") == "hosted"
            and entry.get("sourceSha") == source
            and entry.get("liveSmoke") is False
            and not entry.get("verifiedTestRecovery"),
            "verified_test_recovery_not_eligible")
    failed = entry.get("testRunId")
    failure = entry.get("lastFailure")
    require(type(failed) is int and failed > 0 and failed != successful_run_id
            and isinstance(failure, dict)
            and failure.get("stage") == "test"
            and failure.get("runId") == failed
            and failure.get("code") == "android_test_private_handoff_failed_manual_review",
            "verified_test_recovery_failure_not_proven")

    previous = api(test_token, TEST, f"/actions/runs/{failed}")
    validate_run(previous, TEST, HOSTED_WORKFLOW, failed, source)
    require(previous.get("status") == "completed"
            and previous.get("conclusion") == "failure",
            "verified_test_recovery_original_not_failed")
    prior_jobs = api(test_token, TEST, f"/actions/runs/{failed}/jobs?per_page=100")
    require(prior_jobs.get("total_count") == 1
            and isinstance(prior_jobs.get("jobs"), list)
            and len(prior_jobs["jobs"]) == 1,
            "verified_test_recovery_original_jobs_invalid")
    old_job = prior_jobs["jobs"][0]
    require(old_job.get("conclusion") == "failure"
            and isinstance(old_job.get("steps"), list),
            "verified_test_recovery_original_job_not_failed")
    old_failures = [s.get("name") for s in old_job["steps"]
                    if isinstance(s, dict) and s.get("conclusion") == "failure"]
    publish_step = "Publish verified Test handoff to PRIVATE Release Assets (not Actions Artifact)"
    compiled = "Run unit tests, release lint, and build unsigned and debug APKs"
    prepared = "Prepare immutable signed-chain compatible Test handoff"
    require(old_failures == [publish_step]
            and sum(s.get("name") == compiled and s.get("conclusion") == "success"
                    for s in old_job["steps"] if isinstance(s, dict)) == 1
            and sum(s.get("name") == prepared and s.get("conclusion") == "success"
                    for s in old_job["steps"] if isinstance(s, dict)) == 1,
            "verified_test_recovery_original_failure_not_isolated")

    proven = api(test_token, TEST, f"/actions/runs/{successful_run_id}")
    validate_run(proven, TEST, HOSTED_WORKFLOW, successful_run_id, source)
    require(proven.get("status") == "completed" and proven.get("conclusion") == "success",
            "verified_test_recovery_success_not_proven")
    verify_hosted_execution(test_token, TEST, successful_run_id)
    passing_jobs = api(test_token, TEST,
                       f"/actions/runs/{successful_run_id}/jobs?per_page=100")
    require(passing_jobs.get("total_count") == 1
            and isinstance(passing_jobs.get("jobs"), list)
            and len(passing_jobs["jobs"]) == 1
            and passing_jobs["jobs"][0].get("conclusion") == "success"
            and isinstance(passing_jobs["jobs"][0].get("steps"), list),
            "verified_test_recovery_success_jobs_invalid")
    steps = passing_jobs["jobs"][0]["steps"]
    critical_steps = (
        "Verify exact Test source commit and no signing secrets",
        "Verify source version, Android policy, and notification checks",
        compiled, prepared, "Verify private Release transport policy", publish_step,
    )
    require(all(sum(s.get("name") == name and s.get("conclusion") == "success"
                    for s in steps if isinstance(s, dict)) == 1
                for name in critical_steps)
            and all(s.get("conclusion") != "failure" for s in steps if isinstance(s, dict)),
            "verified_test_recovery_success_steps_incomplete")

    verify_artifact(env.get("TEST_SOURCE_READ_TOKEN") or test_token,
                    TEST, successful_run_id, "cloud-test-verified", source)
    # A proof is never accepted if the success result changes mid-verification.
    require(api(test_token, TEST, f"/actions/runs/{successful_run_id}") == proven,
            "verified_test_recovery_success_changed")

    state, state_blob = json_file(public_token, STATE_PATH)
    require(state.get("version") == 1 and isinstance(state.get("builds"), dict)
            and state["builds"].get(source) == entry,
            "verified_test_recovery_state_changed")
    row = state["builds"][source]
    row["verifiedTestRecovery"] = {
        "failedTestRunId": failed,
        "verifiedTestRunId": successful_run_id,
        "originalFailure": failure["code"],
        "method": "explicit_owner_resume_after_independent_full_verification",
    }
    row["phase"] = "test_verified"
    row["testRunId"] = successful_run_id
    row.pop("lastFailure", None)
    row["updatedAt"] = datetime.now(timezone.utc).isoformat()
    body = {"branch": "main", "sha": state_blob,
            "message": "Reconcile exact separately verified Test handoff (preserve failed run)",
            "content": base64.b64encode((
                json.dumps(state, indent=2, sort_keys=True) + "\n"
            ).encode()).decode()}
    result = api(public_token, RUNNER, "/contents/" + STATE_PATH,
                 method="PUT", payload=body)
    require(bool(result.get("commit", {}).get("sha")),
            "verified_test_recovery_write_uncertain")
    confirmed, _ = json_file(public_token, STATE_PATH)
    require(confirmed == state, "verified_test_recovery_write_unconfirmed")
    record_public(source, "verified_test_independent_recovered",
                  failedTestRunId=failed, testRunId=successful_run_id,
                  publication="not_authorized")
    return confirmed["builds"][source]


def retry_checkout_before_business(pub, test, source, entry, test_account, env, source_workflow):
    """At most one same-SHA retry, only after an attested pre-build HTTPS failure.

    Reserve the retry intent before the second POST. Ambiguous reservation or
    dispatch cannot be retried blindly; no partial Test build is reused.
    """
    require(entry.get("phase") == "test_started" and entry.get("route") == "windows"
            and source_workflow == TEST_WORKFLOW, "checkout_retry_route_invalid")
    old = entry.get("testRunId")
    require(type(old) is int and old > 0, "checkout_retry_original_run_missing")
    original = api(test, TEST, "/actions/runs/" + str(old))
    validate_run(original, TEST, source_workflow, old, source)
    require(original.get("status") == "completed" and original.get("conclusion") == "failure",
            "checkout_retry_original_not_failed")
    require(classify_failed_run(test, TEST, old)
            == "network_retry_exhausted_same_run_no_publication",
            "checkout_retry_failure_not_proven_network")
    jobs = api(test, TEST, "/actions/runs/" + str(old) + "/jobs?per_page=100")
    require(jobs.get("total_count") == 1 and isinstance(jobs.get("jobs"), list)
            and len(jobs["jobs"]) == 1, "checkout_retry_job_proof_incomplete")
    job = jobs["jobs"][0]
    steps = job.get("steps", [])
    require(job.get("conclusion") == "failure" and isinstance(steps, list)
            and any(isinstance(x, dict) and x.get("name", "").startswith(
                ("NETWORK_TRANSIENT_PREFLIGHT", "NETWORK_TRANSIENT_SOURCE_FETCH"))
                    and x.get("conclusion") == "failure" for x in steps)
            and all(x.get("conclusion") in ("skipped", None)
                    for x in steps if isinstance(x, dict) and x.get("name", "").startswith(
                        ("Build unsigned Release APK", "Run unit tests", "Upload verified Windows source"))),
            "checkout_retry_prebuild_boundary_unverified")
    arts = api(test, TEST, "/actions/runs/" + str(old) + "/artifacts?per_page=100")
    require(arts.get("total_count") == 0 and arts.get("artifacts") == [],
            "checkout_retry_original_artifacts_exist")
    require(entry.get("testRetries", 0) == 0 and entry.get("testLiveRetries", 0) == 0,
            "checkout_retry_limit_reached")
    # Dispatched workflow_dispatch on main must still be this exact original source.
    tokens = (env.get("TEST_SOURCE_READ_TOKEN", ""), test,
              env.get("TEST_RUNNER_READ_TOKEN", ""), env.get("TEST_BILLING_READ_TOKEN", ""))
    require(current_source(tokens) == source, "checkout_retry_source_no_longer_main")
    check_idle(TEST, TEST_WORKFLOW, test_account, env)
    require(runner_ready(TEST, env["_test_runner_name"], test_account, env),
            "checkout_retry_windows_runner_not_ready")
    state, blob = json_file(pub, STATE_PATH)
    row = state.get("builds", {}).get(source)
    require(row == entry, "checkout_retry_record_changed_no_repeat")
    row.update(phase="test_retry_reserved", testRetries=1,
               failedTestRunIds=[old], updatedAt=datetime.now(timezone.utc).isoformat())
    payload = {"branch": "main", "sha": blob,
               "message": "Reserve one same-SHA Android pre-build network recovery",
               "content": base64.b64encode((json.dumps(state, indent=2, sort_keys=True)+"\n").encode()).decode()}
    response = api(pub, RUNNER, "/contents/" + STATE_PATH, method="PUT", payload=payload)
    require(bool(response.get("commit", {}).get("sha")), "checkout_retry_reservation_uncertain")
    confirmed, _ = json_file(pub, STATE_PATH)
    require(confirmed == state, "checkout_retry_reservation_unconfirmed")
    fresh = dispatch(test, TEST, TEST_WORKFLOW, test_inputs(entry.get("liveSmoke", False)))
    put_state(pub, source, "test_started", test_run_id=fresh)
    record_public(source, "test_checkout_recovered", previousTestRunId=old,
                  testRunId=fresh, retryCount=1, publication="not_authorized")
    return fresh

def recover_reviewed_interrupted_test(pub, test, source, entry, test_account, sign_account, env, task):
    """One owner-reviewed exact-SHA rebuild after a Windows Test job was cancelled.

    A cancellation is not a compiler failure. Require original attempt-1 job
    metadata to prove the Build step alone was cancelled, every downstream
    test/handoff step was skipped, and no usable artifact was produced. Reserve
    an immutable one-time recovery record before any new dispatch. No old APK,
    test result, signing state, or previous run ID can be reused.
    """
    require(bool(SHA.fullmatch(source)) and entry.get("sourceSha") == source
            and entry.get("phase") == "test_started"
            and entry.get("route") == "windows" and entry.get("liveSmoke") is False,
            "interrupted_recovery_original_entry_invalid")
    require(not any(key in entry for key in (
                "signingRunId", "signingRoute", "signingRecoveryHistory",
                "recoveryFromSigningRunId", "verifiedTestRetry")),
            "interrupted_recovery_signer_or_retry_already_started")
    require(all(type(entry.get(key, 0)) is int and entry.get(key, 0) == 0
                for key in ("testRetries", "testLiveRetries", "testInterruptedRetries"))
            and not entry.get("failedTestRunIds")
            and not entry.get("testInterruptedRecovery")
            and not entry.get("testLiveRecovery"),
            "interrupted_recovery_limit_reached")
    old = entry.get("testRunId")
    failure = entry.get("lastFailure")
    require(type(old) is int and old > 0 and isinstance(failure, dict)
            and failure.get("runId") == old and failure.get("stage") == "test"
            and failure.get("code") in (
                "android_test_or_artifact_failed_manual_review",
                "android_test_cancelled_manual_review",
                "private_workflow_cancelled_manual_review"),
            "interrupted_recovery_reviewed_failure_missing")
    original = api(test, TEST, "/actions/runs/" + str(old))
    validate_run(original, TEST, TEST_WORKFLOW, old, source)
    require(original.get("status") == "completed"
            and original.get("conclusion") in ("failure", "cancelled"),
            "interrupted_recovery_original_not_completed_failure")
    response = api(test, TEST, "/actions/runs/" + str(old) + "/jobs?per_page=100")
    jobs = response.get("jobs")
    require(response.get("total_count") == 2 and isinstance(jobs, list)
            and len(jobs) == 2 and all(isinstance(job, dict) for job in jobs),
            "interrupted_recovery_jobs_ambiguous")
    builds = [job for job in jobs if job.get("name") == "test"]
    companions = [job for job in jobs if job.get("name") ==
                  "Verify private Release handoff idempotence (no APK)"]
    require(len(builds) == 1 and len(companions) == 1
            and companions[0].get("conclusion") == "skipped"
            and companions[0].get("steps") in (None, []),
            "interrupted_recovery_companion_not_skipped")
    job = builds[0]
    require(job.get("run_id") == old and job.get("run_attempt") == 1
            and job.get("status") == "completed"
            and job.get("conclusion") == "cancelled"
            and job.get("runner_name") == task["runnerName"]
            and isinstance(job.get("steps"), list),
            "interrupted_recovery_runner_or_job_invalid")
    steps = job["steps"]
    require(all(isinstance(step, dict) and isinstance(step.get("name"), str)
                for step in steps),
            "interrupted_recovery_steps_invalid")
    results = {step["name"]: step.get("conclusion") for step in steps}
    build_step = "Build unsigned Release APK on Windows"
    required_before = (
        "Verify Windows Runner", "Verify JDK 17", "Verify Git and Bash",
        "Verify Python", "Verify Android SDK", "Verify exact checked out commit",
        "Verify Gradle wrapper 9.5.0 and Android plugin",
    )
    guarded_after = (
        "Verify release version and Test source guardrails",
        "Test live chart evidence verifier",
        "Clear prior test reports before validation",
        "Run unit tests, release lint and debug APK build",
        "Verify live chart execution evidence",
        "Verify actual public calendar network execution",
        "Verify release and debug notification manifests",
        "Prepare private verified Windows signing handoff",
        "Verify private Release transport policy",
        "Publish verified Test handoff to PRIVATE Release Assets (not Actions Artifact)",
    )
    require(len(results) == len(steps)
            and all(results.get(name) == "success" for name in required_before)
            and results.get(build_step) == "cancelled"
            and all(results.get(name) == "skipped" for name in guarded_after)
            and {name for name, result in results.items() if result == "cancelled"}
                == {build_step}
            and not any(result == "failure" for result in results.values()),
            "interrupted_recovery_cancellation_boundary_unverified")
    arts = api(test, TEST, "/actions/runs/" + str(old) + "/artifacts?per_page=100")
    require(arts.get("total_count") == 0 and arts.get("artifacts") == [],
            "interrupted_recovery_original_artifacts_exist")
    # The replacement must still dispatch on the same Test/main SHA; later
    # wait_run independently validates the replacement Run's immutable head_sha.
    try:
        current = current_source((
            env.get("TEST_SOURCE_READ_TOKEN", ""), test,
            env.get("TEST_RUNNER_READ_TOKEN", ""),
            env.get("TEST_BILLING_READ_TOKEN", "")))
        require(current == source, "interrupted_recovery_source_no_longer_main")
    except Hold as error:
        if str(error) != "test_main_contents_read_permission_missing":
            raise
    for repo, workflow, account in (
            (TEST, TEST_WORKFLOW, test_account),
            (TEST, HOSTED_WORKFLOW, test_account),
            (SIGNER, SIGN_WORKFLOW, sign_account),
            (SIGNER, CLOUD_SIGN_WORKFLOW, sign_account)):
        check_idle(repo, workflow, account, env)
    require(runner_ready(TEST, task["runnerName"], test_account, env),
            "interrupted_recovery_windows_runner_not_ready")
    state, blob = json_file(pub, STATE_PATH)
    row = state.get("builds", {}).get(source)
    require(state.get("version") == 1 and row == entry,
            "interrupted_recovery_record_changed_no_repeat")
    row.update(
        phase="test_retry_reserved", testInterruptedRetries=1,
        failedTestRunIds=[old],
        testInterruptedRecovery={
            "originalTestRunId": old,
            "reviewedFailure": dict(failure),
            "mode": "explicit_cancelled_build_full_rebuild",
        },
        updatedAt=datetime.now(timezone.utc).isoformat())
    payload = {
        "branch": "main", "sha": blob,
        "message": "Reserve one reviewed exact-SHA interrupted Android rebuild",
        "content": base64.b64encode(
            (json.dumps(state, indent=2, sort_keys=True) + "\n").encode()).decode(),
    }
    saved = api(pub, RUNNER, "/contents/" + STATE_PATH,
                method="PUT", payload=payload)
    require(bool(saved.get("commit", {}).get("sha")),
            "interrupted_recovery_reservation_uncertain")
    confirmed, _ = json_file(pub, STATE_PATH)
    require(confirmed == state,
            "interrupted_recovery_reservation_unconfirmed")
    fresh = dispatch(test, TEST, TEST_WORKFLOW, test_inputs(False))
    require(fresh != old, "interrupted_recovery_new_run_id_not_distinct")
    put_state(pub, source, "test_started", test_run_id=fresh)
    record_public(source, "test_interrupted_recovery_started",
                  previousTestRunId=old, testRunId=fresh, retryCount=1,
                  publication="not_authorized")
    return fresh


def recover_reviewed_live_test(pub, test, source, entry, test_account, sign_account, env, task):
    """One explicit full rebuild after a reviewed live-validation failure.

    This does not infer a transient network error from public step names. An
    operator must inspect the private failure and opt in on an exact-SHA resume.
    The failed attempt remains in history; no APK, test result or signing state
    is reused. The replacement is a first-attempt run with all original gates.
    """
    require(bool(SHA.fullmatch(source)) and entry.get("sourceSha") == source and entry.get("phase") == "test_started"
            and entry.get("route") == "windows" and entry.get("liveSmoke") is True,
            "live_recovery_original_entry_invalid")
    require(not any(key in entry for key in ("signingRunId", "signingRoute",
                "signingRecoveryHistory", "recoveryFromSigningRunId")),
            "live_recovery_signer_already_reserved")
    require(type(entry.get("testRetries", 0)) is int and entry.get("testRetries", 0) == 0
            and type(entry.get("testLiveRetries", 0)) is int
            and entry.get("testLiveRetries", 0) == 0
            and not entry.get("failedTestRunIds") and not entry.get("testLiveRecovery"),
            "live_recovery_limit_reached")
    old = entry.get("testRunId")
    failure = entry.get("lastFailure")
    require(type(old) is int and old > 0 and isinstance(failure, dict)
            and failure.get("runId") == old and failure.get("stage") == "test"
            and failure.get("code") == "android_live_validation_failed_or_skipped",
            "live_recovery_reviewed_failure_missing")
    original = api(test, TEST, "/actions/runs/" + str(old))
    validate_run(original, TEST, TEST_WORKFLOW, old, source)
    require(original.get("status") == "completed" and original.get("conclusion") == "failure",
            "live_recovery_original_not_failed")
    evidence = api(test, TEST, "/actions/runs/" + str(old) + "/jobs?per_page=100")
    jobs = evidence.get("jobs")
    require(type(evidence.get("total_count")) is int and isinstance(jobs, list)
            and len(jobs) == evidence["total_count"] and 1 <= len(jobs) <= 2
            and all(isinstance(job, dict) for job in jobs),
            "live_recovery_job_proof_incomplete")
    builds = [job for job in jobs if job.get("name") == "test"]
    require(len(builds) == 1, "live_recovery_build_job_missing")
    job = builds[0]
    require(job.get("status") == "completed" and job.get("conclusion") == "failure"
            and job.get("runner_name") == task["runnerName"]
            and all(other.get("name") == "Verify real-source chart continuity without artifacts"
                    and other.get("status") == "completed" and other.get("conclusion") == "skipped"
                    for other in jobs if other is not job),
            "live_recovery_execution_mismatch")
    steps = job.get("steps")
    require(isinstance(steps, list) and all(isinstance(step, dict) for step in steps),
            "live_recovery_step_proof_missing")
    results = {step.get("name"): step.get("conclusion") for step in steps}
    require(len(results) == len(steps), "live_recovery_duplicate_steps")
    required = (
        "Verify exact checked out commit", "Verify release version and Test source guardrails",
        "Build unsigned Release APK on Windows", "Test live chart evidence verifier",
        "Clear prior test reports before validation", "Verify actual public calendar network execution",
    )
    failed = {name for name, outcome in results.items() if outcome == "failure"}
    require(all(results.get(name) == "success" for name in required)
            and failed == {"Run unit tests, release lint and debug APK build",
                           "Verify live chart execution evidence"},
            "live_recovery_failure_boundary_unverified")
    guarded = (
        "Verify release and debug notification manifests",
        "Prepare private verified Windows signing handoff",
        "Verify private Release transport policy",
        "Publish verified Test handoff to PRIVATE Release Assets (not Actions Artifact)",
    )
    require(all(results.get(name) == "skipped" for name in guarded),
            "live_recovery_handoff_already_started")
    artifacts = api(test, TEST, "/actions/runs/" + str(old) + "/artifacts?per_page=100")
    require(artifacts.get("total_count") == 0 and artifacts.get("artifacts") == [],
            "live_recovery_original_artifacts_exist")
    # Readable main must still match. When Contents:read is unavailable, use the
    # same manual-SHA contract as a new build: validate the new Run's head_sha
    # before accepting any evidence or entering signing.
    try:
        current = current_source((env.get("TEST_SOURCE_READ_TOKEN", ""), test,
                                 env.get("TEST_RUNNER_READ_TOKEN", ""),
                                 env.get("TEST_BILLING_READ_TOKEN", "")))
        require(current == source, "live_recovery_source_no_longer_main")
    except Hold as error:
        if str(error) != "test_main_contents_read_permission_missing":
            raise
    for repo, workflow, account in (
            (TEST, TEST_WORKFLOW, test_account), (TEST, HOSTED_WORKFLOW, test_account),
            (SIGNER, SIGN_WORKFLOW, sign_account), (SIGNER, CLOUD_SIGN_WORKFLOW, sign_account)):
        check_idle(repo, workflow, account, env)
    require(runner_ready(TEST, task["runnerName"], test_account, env),
            "live_recovery_windows_runner_not_ready")
    state, blob = json_file(pub, STATE_PATH)
    row = state.get("builds", {}).get(source)
    require(state.get("version") == 1 and row == entry,
            "live_recovery_record_changed_no_repeat")
    row.update(phase="test_retry_reserved", testLiveRetries=1, failedTestRunIds=[old],
               testLiveRecovery={"originalTestRunId": old, "reviewedFailure": dict(failure),
                                 "mode": "explicit_reviewed_full_rebuild"},
               updatedAt=datetime.now(timezone.utc).isoformat())
    payload = {"branch": "main", "sha": blob,
               "message": "Reserve one reviewed exact-SHA live-validation rebuild",
               "content": base64.b64encode((json.dumps(state, indent=2, sort_keys=True)+"\n").encode()).decode()}
    saved = api(pub, RUNNER, "/contents/" + STATE_PATH, method="PUT", payload=payload)
    require(bool(saved.get("commit", {}).get("sha")), "live_recovery_reservation_uncertain")
    confirmed, _ = json_file(pub, STATE_PATH)
    require(confirmed == state, "live_recovery_reservation_unconfirmed")
    fresh = dispatch(test, TEST, TEST_WORKFLOW, test_inputs(True))
    require(fresh != old, "live_recovery_new_run_id_not_distinct")
    put_state(pub, source, "test_started", test_run_id=fresh)
    record_public(source, "test_live_recovery_started", previousTestRunId=old,
                  testRunId=fresh, retryCount=1, liveValidationRequested=True,
                  publication="not_authorized")
    return fresh


def verify_execution_runner(token, repo, rid, expected):
    """A successful job must actually have run on the approved private service."""
    response = api(token, repo, "/actions/runs/" + str(rid) + "/jobs?per_page=100")
    jobs = response.get("jobs")
    count = response.get("total_count")
    require(type(count) is int and 0 < count <= 100
            and isinstance(jobs, list) and len(jobs) == count,
            "private_run_jobs_incomplete")
    completed = [job for job in jobs
                 if job.get("runner_name") == expected
                 and job.get("conclusion") == "success"]
    require(len(completed) == 1, "expected_private_runner_not_verified")


def verify_hosted_execution(token, repo, rid):
    """Cloud results must be from exactly one successful standard Ubuntu job."""
    response = api(token, repo, "/actions/runs/" + str(rid) + "/jobs?per_page=100")
    jobs = response.get("jobs")
    require(response.get("total_count") == 1 and isinstance(jobs, list)
            and len(jobs) == 1, "hosted_run_jobs_ambiguous")
    job = jobs[0]
    labels = job.get("labels")
    require(job.get("conclusion") == "success" and isinstance(labels, list)
            and "ubuntu-24.04" in labels and "self-hosted" not in labels,
            "hosted_standard_ubuntu_not_verified")


def verify_artifact(token, repo, rid, expected, source):
    """Verify exact private Release Assets metadata, never Actions Artifact storage."""
    require(isinstance(source, str) and SHA.fullmatch(source)
            and type(rid) is int and rid > 0, "release_transport_identity_invalid")
    require((repo == TEST and expected in ("windows-test-verified", "cloud-test-verified"))
            or (repo == SIGNER and expected == "windows-signed-release"),
            "release_kind_not_allowlisted")
    kind = "test" if repo == TEST else "signed"
    tag = "verified-" + kind + "-" + source + "-run-" + str(rid)
    release = api(token, repo, "/releases/tags/" + tag)
    require(release.get("tag_name") == tag and release.get("prerelease") is True
            and release.get("draft") is False, "private_release_not_verified")
    assets = release.get("assets")
    require(isinstance(assets, list) and len(assets) == 1, "private_release_assets_not_unique")
    item = assets[0]
    require(isinstance(item, dict)
            and item.get("name") == "verified-" + kind + "-bundle.zip"
            and item.get("state") == "uploaded"
            and type(item.get("id")) is int and item["id"] > 0
            and type(item.get("size")) is int and 1024 < item["size"] <= 240 * 1024 * 1024
            and (item.get("digest") is None or
                 re.fullmatch(r"sha256:[a-f0-9]{64}", str(item["digest"])) is not None),
            "private_release_asset_unverified")
    if kind == "test":
        ref = api(token, repo, "/git/ref/tags/" + tag)
        require(ref.get("ref") == "refs/tags/" + tag
                and ref.get("object", {}).get("type") == "commit"
                and ref.get("object", {}).get("sha") == source,
                "private_release_source_tag_mismatch")


def choose_signer_route(task, account, env):
    """Independent verified allowance for chaonpu signing account."""
    usage = account_usage("chaonpu", account, env)
    capacity = hosted_capacity(usage, task)
    if capacity == "available":
        return "cloud", CLOUD_SIGN_WORKFLOW
    if capacity == "unknown":
        if not env.get(account.get("billingSecret", ""), ""):
            raise Hold("signer_billing_read_token_missing")
        raise Hold("signer_allowance_unverified_no_dispatch")
    if capacity in ("insufficient", "exhausted"):
        require(runner_ready(SIGNER, task["signingRunnerName"], account, env),
                "signer_windows_runner_not_verified")
        return "windows", SIGN_WORKFLOW
    raise Hold("no_verified_android_signing_route")


def sign_route_for(entry):
    route = entry.get("signingRoute", "windows")
    require(route in ("windows", "cloud"), "registered_signer_route_invalid")
    return route, CLOUD_SIGN_WORKFLOW if route == "cloud" else SIGN_WORKFLOW


def record_public(source, phase, **extra):
    print(json.dumps({"sourceSha": source, "phase": phase, **extra}, sort_keys=True), flush=True)


def test_inputs(live_smoke):
    require(type(live_smoke) is bool, "invalid_live_validation_option")
    return {"live_smoke": "true" if live_smoke else "false"}


def verify_live_execution(token, rid):
    """Read only step/artifact metadata; evidence details stay in private Test."""
    value = api(token, TEST, "/actions/runs/" + str(rid) + "/jobs?per_page=100")
    jobs = value.get("jobs")
    require(type(value.get("total_count")) is int and isinstance(jobs, list)
            and value["total_count"] == len(jobs) and 1 <= len(jobs) <= 2
            and all(isinstance(job, dict) and job.get("run_id") == rid for job in jobs),
            "live_validation_job_unverified")
    marker = "Verify live chart execution evidence"
    builds = [job for job in jobs if isinstance(job.get("steps"), list)
              and any(isinstance(step, dict) and step.get("name") == marker
                      for step in job["steps"])]
    require(len(builds) == 1, "live_validation_execution_missing_or_skipped")
    build = builds[0]
    require(build.get("status") == "completed" and build.get("conclusion") == "success",
            "live_validation_job_unverified")
    # workflow_dispatch also lists the push-only chart job. Only that exact,
    # completed/skipped job may accompany the fully verified build.
    others = [job for job in jobs if job is not build]
    require(all(job.get("name") == "Verify real-source chart continuity without artifacts"
                and job.get("status") == "completed" and job.get("conclusion") == "skipped"
                and job.get("steps") in (None, []) for job in others),
            "live_validation_job_unverified")
    steps = [x for x in build["steps"] if isinstance(x, dict)
             if x.get("name") == "Verify live chart execution evidence"]
    require(len(steps) == 1 and steps[0].get("status") == "completed"
            and steps[0].get("conclusion") == "success",
            "live_validation_execution_missing_or_skipped")
    # The bound private Release contains live chart evidence in verification.json.


def run(env, *, execute=False, resume=False, requested_sha="", live_smoke=False,
        recover_live_validation=False, verified_test_run_id=0,
        recover_signer_prekey=False, recover_interrupted_test=False):
    require(not recover_live_validation or (execute and resume),
            "live_recovery_requires_explicit_execute_resume")
    require(not recover_interrupted_test or
            (execute and resume and bool(requested_sha)
             and not recover_live_validation and not recover_signer_prekey
             and not verified_test_run_id),
            "interrupted_recovery_requires_explicit_owner_resume")
    require(type(verified_test_run_id) is int and verified_test_run_id >= 0,
            "verified_test_run_id_invalid")
    require(not recover_signer_prekey or
            (execute and resume and bool(requested_sha)
             and not recover_live_validation and not verified_test_run_id),
            "signer_prekey_recovery_requires_explicit_resume")
    require(not verified_test_run_id or
            (execute and resume and bool(requested_sha) and not recover_live_validation),
            "verified_test_recovery_requires_explicit_owner_resume")
    pub = env.get("GH_TOKEN", "")
    test = env.get("TEST_ACTIONS_READ_TOKEN", "")
    sign = env.get("CHAONPU_ACTIONS_READ_TOKEN", "")
    config, _ = json_file(pub, CONFIG_PATH)
    task = config.get("tasks", {}).get("android", {})
    require(task.get("repo") == TEST and task.get("signingRepo") == SIGNER
            and task.get("windowsWorkflow") == TEST_WORKFLOW
            and task.get("signingWindowsWorkflow") == SIGN_WORKFLOW
            and task.get("signingCloudWorkflow", CLOUD_SIGN_WORKFLOW) == CLOUD_SIGN_WORKFLOW,
            "android_workflow_configuration_changed")
    # A resumed exact-source run may be older than current Test/main.
    # New builds, however, must always start from the current main SHA.
    if resume:
        require(bool(requested_sha) and SHA.fullmatch(requested_sha),
                "resume_requires_original_source_sha")
    branch_verified = False
    source = requested_sha if resume else ""
    if not resume:
        try:
            source = current_source((
                env.get("TEST_SOURCE_READ_TOKEN", ""),
                env.get("TEST_ACTIONS_READ_TOKEN", ""),
                env.get("TEST_RUNNER_READ_TOKEN", ""),
                env.get("TEST_BILLING_READ_TOKEN", "")))
            branch_verified = True
            if requested_sha:
                require(source == requested_sha, "requested_sha_not_current_test_main")
        except Hold as exc:
            if str(exc) != "test_main_contents_read_permission_missing":
                raise
            # An operator-supplied SHA is a reservation key, NOT verified source.
            # The subsequent exact Test workflow_dispatch Run's head_sha must
            # prove it was truly main at dispatch time, before signing begins.
            source = requested_sha
            if execute and not source:
                raise Hold("source_sha_required_without_contents_read") from None
    if source:
        require(isinstance(source, str) and bool(SHA.fullmatch(source)), "invalid_source_sha")
    state, _ = json_file(pub, STATE_PATH)
    require(state.get("version") == 1 and isinstance(state.get("builds"), dict),
            "state_schema_invalid")
    entry = state["builds"].get(source)
    # Resume/recovery always uses the original reserved option, never the new UI default.
    if entry is not None:
        registered_live = entry.get("liveSmoke", False)
        require(type(registered_live) is bool, "registered_live_validation_option_invalid")
        if execute and not resume and live_smoke and not registered_live:
            raise Hold("registered_build_without_live_validation_use_new_source")
        live_smoke = registered_live
    test_inputs(live_smoke)
    test_account = config["accounts"]["anwpustudent-lab"]
    sign_account = config["accounts"]["chaonpu"]
    if entry is not None:
        require(isinstance(entry, dict), "registered_android_entry_invalid")
        route = entry.get("route", "windows")
        require(route in ("windows", "hosted"), "registered_android_route_unknown")
        plan = {"route": route, "reason": "registered_original_route",
                "hostedQuotaGuaranteed": False}
    else:
        # Use the shared 100-minute threshold before any dispatch. Unknown
        # billing pauses execution rather than assuming self-hosted eligibility.
        billing = (account_usage("anwpustudent-lab", test_account, env)
                   if test_account.get("billingSecret") else {})
        plan = choose_route(task, billing)
        route = plan["route"]
    source_workflow = workflow_for(route) if route in ("windows", "hosted") else None
    source_artifact = artifact_for(route) if route in ("windows", "hosted") else None
    if not execute:
        test_probe = runner_for_repo(TEST, task["runnerName"],
                                       runner_account(TEST, test_account, env), env)
        sign_probe = runner_for_repo(SIGNER, task["signingRunnerName"], sign_account, env)
        def is_ready(item):
            return (item.get("status") == "online" and item.get("busy") is False
                    and item.get("labelsVerified") is True)
        record_public(source or None, "read_only",
                      priorPhase=entry.get("phase") if entry else None,
                      branchShaVerified=branch_verified,
                      manualSourceShaRequired=not bool(source),
                      liveValidationRequested=live_smoke,
                      route=route, routeReason=plan["reason"],
                      hostedQuotaGuaranteed=False,
                      testRunnerReady=is_ready(test_probe),
                      signerRunnerReady=is_ready(sign_probe),
                      testRunnerProbe={"read": test_probe.get("read"),
                                       "status": test_probe.get("status")},
                      signerRunnerProbe={"read": sign_probe.get("read"),
                                         "status": sign_probe.get("status")},
                      testWorkflowActiveStatus=existing_attempt(
                          TEST, TEST_WORKFLOW, test_account, env).get("status"),
                      signingWorkflowActiveStatus=existing_attempt(
                          SIGNER, SIGN_WORKFLOW, sign_account, env).get("status"),
                      hostedTestWorkflowStatus=existing_attempt(
                          TEST, HOSTED_WORKFLOW, test_account, env).get("status"))
        return

    if recover_live_validation:
        require(isinstance(entry, dict) and entry.get("phase") == "test_started",
                "live_recovery_no_failed_test_to_review")
    if recover_interrupted_test:
        require(isinstance(entry, dict) and entry.get("phase") == "test_started",
                "interrupted_recovery_no_failed_test_to_review")
    if recover_signer_prekey:
        require(isinstance(entry, dict) and entry.get("phase") == "signer_started"
                and entry.get("sourceSha") == source
                and entry.get("signingRoute") == "cloud",
                "signer_prekey_no_failed_hosted_signer_to_review")

    # A signed and verified exact-SHA source is already complete. This is a
    # truthful no-op, not an error and never a second dispatch/build/sign.
    if entry is not None and entry.get("phase") == "signed_verified":
        require(entry.get("sourceSha") == source
                and type(entry.get("testRunId")) is int and entry["testRunId"] > 0
                and type(entry.get("signingRunId")) is int and entry["signingRunId"] > 0,
                "registered_signed_proof_incomplete")
        record_public(source, "already_signed", status="skipped",
                      reason="source_already_signed_verified_no_rebuild",
                      priorPhase="signed_verified", testRunId=entry["testRunId"],
                      signingRunId=entry["signingRunId"],
                      publication="not_authorized_no_public_apk")
        return

    require(route in ("windows", "hosted"), "hosted_allowance_unverified_dispatch_paused")
    if resume:
        require(bool(requested_sha) and SHA.fullmatch(requested_sha),
                "resume_requires_original_source_sha")
        require(isinstance(entry, dict) and entry.get("sourceSha") == source
                and entry.get("phase") in ("test_started", "test_verified", "signer_started"),
                "no_resumable_original_attempt")
    else:
        require(entry is None, "source_already_registered_no_redispatch")
        check_idle(TEST, TEST_WORKFLOW, test_account, env)
        check_idle(TEST, HOSTED_WORKFLOW, test_account, env)
        check_idle(SIGNER, SIGN_WORKFLOW, sign_account, env)
        check_idle(SIGNER, CLOUD_SIGN_WORKFLOW, sign_account, env)
        choose_signer_route(task, sign_account, env)
        require(route == "hosted" or runner_ready(
                    TEST, task["runnerName"], test_account, env,
                    wait_if_busy=True),
                "required_private_test_runner_not_ready")
        # A manual Test or signer job may have started during the bounded wait.
        # Revalidate all workflows BEFORE reserving or dispatching anything.
        check_idle(TEST, TEST_WORKFLOW, test_account, env)
        check_idle(TEST, HOSTED_WORKFLOW, test_account, env)
        check_idle(SIGNER, SIGN_WORKFLOW, sign_account, env)
        check_idle(SIGNER, CLOUD_SIGN_WORKFLOW, sign_account, env)
        reserve(pub, source, route=route, live_smoke=live_smoke)
        # This exact route is fixed before the first potentially irreversible POST.
        # A failed cloud job must NOT be redispatched to Windows after it starts.
        test_run = dispatch(test, TEST, source_workflow, test_inputs(live_smoke))
        put_state(pub, source, "test_started", test_run_id=test_run)
        record_public(source, "test_started", testRunId=test_run,
                      liveValidationRequested=live_smoke,
                      route=route, quotaBasis=plan["reason"])
        entry = {"phase": "test_started", "testRunId": test_run, "route": route}

    if verified_test_run_id:
        entry = recover_independent_verified_test(
            pub, test, source, entry, verified_test_run_id, env)
    if recover_interrupted_test:
        recover_reviewed_interrupted_test(
            pub, test, source, entry, test_account, sign_account, env, task)
        state, _ = json_file(pub, STATE_PATH)
        entry = state["builds"][source]
    if recover_live_validation:
        recover_reviewed_live_test(pub, test, source, entry, test_account, sign_account, env, task)
        state, _ = json_file(pub, STATE_PATH)
        entry = state["builds"][source]

    retry_verified = False
    if entry["phase"] == "test_started":
        test_run = entry.get("testRunId")
        require(type(test_run) is int and test_run > 0, "unknown_test_dispatch_no_retry")
        failure = entry.get("lastFailure")
        if (resume and route == "windows" and not live_smoke
                and isinstance(failure, dict)
                and failure.get("stage") == "test"
                and failure.get("runId") == test_run
                and failure.get("code") == "android_test_private_handoff_failed_manual_review"):
            retry_verified = verify_completed_test_handoff_retry(
                test, source_workflow, test_run, source, task["runnerName"])
        if not retry_verified:
            try:
                wait_recorded(pub, source, "test", test, TEST,
                              source_workflow, test_run, source)
            except Hold as failure:
                if str(failure) != "network_retry_exhausted_same_run_no_publication":
                    raise
                latest, _ = json_file(pub, STATE_PATH)
                recorded = latest["builds"].get(source, {})
                retry_env = dict(env, _test_runner_name=task["runnerName"])
                test_run = retry_checkout_before_business(pub, test, source, recorded,
                                                          test_account, retry_env, source_workflow)
                wait_recorded(pub, source, "test", test, TEST,
                              source_workflow, test_run, source)
        if route == "hosted":
            verify_hosted_execution(test, TEST, test_run)
        else:
            verify_execution_runner(test, TEST, test_run, task["runnerName"])
        verify_artifact(env.get("TEST_SOURCE_READ_TOKEN") or test, TEST, test_run, source_artifact, source)
        if live_smoke:
            verify_live_execution(test, test_run)
        if retry_verified:
            put_state(pub, source, "test_verified", verified_test_retry=True)
            record_public(source, "test_handoff_retry_verified", testRunId=test_run,
                          originalAttempt=1, successfulAttempt=2,
                          publication="not_authorized")
        else:
            put_state(pub, source, "test_verified")
        record_public(source, "test_verified", testRunId=test_run,
                      liveValidation="passed" if live_smoke else "not_requested")
        entry = {"phase": "test_verified", "testRunId": test_run}

    if entry["phase"] == "test_verified":
        test_run = entry["testRunId"]
        # Never create another Test job on resume. On an attested same-run
        # handoff rerun, reverify BOTH attempts instead of rejecting attempt 2.
        if retry_verified or registered_test_handoff_retry(entry, test_run):
            verify_completed_test_handoff_retry(
                test, source_workflow, test_run, source, task["runnerName"])
        else:
            wait_recorded(pub, source, "test", test, TEST,
                          source_workflow, test_run, source)
        verify_artifact(env.get("TEST_SOURCE_READ_TOKEN") or test, TEST, test_run, source_artifact, source)
        if live_smoke:
            verify_live_execution(test, test_run)
        check_idle(SIGNER, SIGN_WORKFLOW, sign_account, env)
        check_idle(SIGNER, CLOUD_SIGN_WORKFLOW, sign_account, env)
        signing_route, signing_workflow = choose_signer_route(task, sign_account, env)
        # Persist chosen signing route AND irreversible intent before POST.
        put_state(pub, source, "signer_reserved", signing_route=signing_route)
        sign_run = dispatch(sign, SIGNER, signing_workflow,
                            {"test_run_id": str(test_run), "source_commit": source})
        put_state(pub, source, "signer_started", signing_run_id=sign_run)
        record_public(source, "signer_started", signingRunId=sign_run,
                      signingRoute=signing_route)
        entry = {"phase": "signer_started", "testRunId": test_run,
                 "signingRunId": sign_run, "signingRoute": signing_route}

    if entry["phase"] == "signer_started":
        sign_run = entry.get("signingRunId")
        require(type(sign_run) is int and sign_run > 0,
                "unknown_signing_dispatch_no_retry")
        signing_route, signing_workflow = sign_route_for(entry)
        if recover_signer_prekey:
            origin = prekey_test_origin(entry)
            require(origin == route and not live_smoke and signing_route == "cloud",
                    "signer_prekey_registered_route_mismatch")
            if origin == "hosted":
                verify_prekey_hosted_test(test, entry["testRunId"], source)
            else:
                verify_completed_test_handoff_retry(
                    test, source_workflow, entry["testRunId"], source,
                    task["runnerName"])
                verify_execution_runner(test, TEST, entry["testRunId"], task["runnerName"])
            verify_artifact(env.get("TEST_SOURCE_READ_TOKEN") or test, TEST,
                            entry["testRunId"], source_artifact, source)
            verify_cloud_signer_prekey_failure(sign, sign_run)
            check_idle(SIGNER, SIGN_WORKFLOW, sign_account, env)
            check_idle(SIGNER, CLOUD_SIGN_WORKFLOW, sign_account, env)
            new_route, new_workflow = choose_signer_route(task, sign_account, env)
            require(new_route == "cloud" and new_workflow == CLOUD_SIGN_WORKFLOW,
                    "signer_prekey_recovery_requires_hosted_capacity")
            reserve_signer_prekey_recovery(pub, source, entry)
            # Exactly one new signer dispatch, after durable reservation; a
            # failed/uncertain POST is never replayed.
            old_run = sign_run
            sign_run = dispatch(sign, SIGNER, CLOUD_SIGN_WORKFLOW, {
                "test_run_id": str(entry["testRunId"]), "source_commit": source})
            require(sign_run != old_run, "signer_prekey_same_signer_run_id")
            put_state(pub, source, "signer_started", signing_run_id=sign_run)
            record_public(source, "signer_prekey_recovery_started",
                          oldSigningRunId=old_run, signingRunId=sign_run,
                          testRunId=entry["testRunId"],
                          publication="not_authorized")
            entry = {**entry, "phase": "signer_started", "signingRunId": sign_run,
                     "signingPrekeyRecovery": {"oldSigningRunId": old_run,
                                              "recoveryCount": 1}}
        recovered_retry = False
        if resume and signing_route == "windows":
            # A finished signer rerun still relies on the original exact Test.
            if (retry_verified or
                    registered_test_handoff_retry(entry, entry["testRunId"])):
                verify_completed_test_handoff_retry(
                    test, source_workflow, entry["testRunId"], source,
                    task["runnerName"])
            else:
                wait_recorded(pub, source, "test", test, TEST,
                              source_workflow, entry["testRunId"], source)
            if route == "hosted":
                verify_hosted_execution(test, TEST, entry["testRunId"])
            else:
                verify_execution_runner(test, TEST, entry["testRunId"], task["runnerName"])
            verify_artifact(env.get("TEST_SOURCE_READ_TOKEN") or test, TEST, entry["testRunId"], source_artifact, source)
            if live_smoke:
                verify_live_execution(test, entry["testRunId"])
            recovered_retry = verify_completed_signer_retry(
                sign, signing_workflow, sign_run, task["signingRunnerName"])
        if not recovered_retry:
            wait_recorded(pub, source, "signer", sign, SIGNER,
                          signing_workflow, sign_run)
        else:
            record_public(source, "signer_retry_verified", signingRunId=sign_run,
                          signingRunAttempt=2, testRunId=entry["testRunId"],
                          dispatches=0, publication="not_authorized")
        if signing_route == "cloud":
            verify_hosted_execution(sign, SIGNER, sign_run)
        else:
            verify_execution_runner(sign, SIGNER, sign_run, task["signingRunnerName"])
        verify_artifact(env.get("CHAONPU_SOURCE_READ_TOKEN") or sign, SIGNER, sign_run, "windows-signed-release", source)
        put_state(pub, source, "signed_verified")
        record_public(source, "signed_verified", testRunId=entry["testRunId"],
                      signingRunId=sign_run,
                      publication="not_authorized_no_public_apk")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--live-smoke", action="store_true")
    parser.add_argument("--recover-live-validation", action="store_true")
    parser.add_argument("--recover-signer-prekey", action="store_true")
    parser.add_argument("--recover-interrupted-test", action="store_true")
    parser.add_argument("--source-sha", default="")
    parser.add_argument("--verified-test-run-id", type=int, default=0)
    args = parser.parse_args()
    try:
        require(not args.resume or args.execute, "resume_requires_execute")
        run(os.environ, execute=args.execute, resume=args.resume,
            requested_sha=args.source_sha, live_smoke=args.live_smoke,
            recover_live_validation=args.recover_live_validation,
            verified_test_run_id=args.verified_test_run_id,
            recover_signer_prekey=args.recover_signer_prekey,
            recover_interrupted_test=args.recover_interrupted_test)
        return 0
    except Hold as exc:
        reason = str(exc)
        retry_exhausted = reason == "network_retry_exhausted_same_run_no_publication"
        print(json.dumps({
            "status": "network_retry_exhausted" if retry_exhausted else "hold",
            "reason": reason,
            "retryScope": "original_run_only_no_new_dispatch",
            "safeToRedispatch": False,
            "publication": "not_authorized",
        }), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

