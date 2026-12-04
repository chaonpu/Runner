"""Actions-only private readiness metadata; no Contents/status permission.

Dedicated private producers must emit exact run-bound evidence. Absence is HOLD.
No private code, artifacts, ledger, holdings or logs are requested.
"""
from datetime import date, datetime, timezone
import re
from urllib.error import HTTPError

from scheduler.production_registry import RegistryGuard

REPO = "chaonpu/Stock"
WORKFLOWS = {"stock_a": "production-readiness-a.yml", "stock_us": "production-readiness-us.yml"}
CLOUD_WORKFLOWS = {"stock_a": "production-readiness-cloud-a.yml", "stock_us": "production-readiness-cloud-us.yml"}
STEP = "Attest live readiness"
LIGHT_STEP = "Attest light readiness"
EXISTING_STEP = "Attest existing authoritative market state"
SHA = re.compile(r"^[0-9a-f]{40}$")


def hold(reason):
    return {"evidenceStatus": reason, "exchangeSessionVerified": False,
            "marketDataReady": False, "selectionInputsVerified": False,
            "sourceSamplesReady": False, "postRunValidationRequired": False,
            "sourceSha": "", "observedAt": None, "productionReady": False}


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("timestamp_missing")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp_ambiguous")
    return result.astimezone(timezone.utc)


def inspect(reader, task, day, now, publication_mode="formal", *, expected_run_id=None, expected_workflow=None, expected_calendar_revision=None):
    """Require newest original readiness Run, exact dated job and final step.

    The private producer must independently check live session completion,
    complete quotes and complete selection inputs for this exact day/source.
    Returned SHA is a fresh SOURCE CANDIDATE, not a claim of current main.
    Actual production Run SHA must match before binding/private admission.
    """
    if task not in WORKFLOWS or publication_mode not in ("formal", "theoretical_catchup") or not isinstance(now, datetime) or now.tzinfo is None:
        raise RegistryGuard("readiness_evidence_request_invalid")
    try:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError()
    except (TypeError, ValueError):
        raise RegistryGuard("readiness_evidence_date_invalid") from None
    workflow = expected_workflow or WORKFLOWS[task]
    if workflow not in (WORKFLOWS[task], CLOUD_WORKFLOWS[task]):
        raise RegistryGuard("readiness_workflow_not_allowlisted")
    try:
        listing = reader.get(f"/repos/{REPO}/actions/workflows/{workflow}/runs"
                             "?event=workflow_dispatch&branch=main&per_page=1")
        if (not isinstance(listing, dict) or type(listing.get("total_count")) is not int
                or listing["total_count"] < 0 or not isinstance(listing.get("workflow_runs"), list)):
            return hold("hold_evidence_response_invalid")
        rows = listing["workflow_runs"]
        if listing["total_count"] == 0 and not rows:
            return hold("hold_private_readiness_evidence_missing")
        if listing["total_count"] < 1 or len(rows) != 1:
            return hold("hold_evidence_response_invalid")
        run = rows[0]
        if (not isinstance(run, dict) or type(run.get("id")) is not int
                or not re.fullmatch(r"[1-9][0-9]{7,19}", str(run["id"]))
                or run.get("repository", {}).get("full_name") != REPO
                or run.get("path", "").split("@")[0] != ".github/workflows/" + workflow
                or run.get("event") != "workflow_dispatch" or run.get("head_branch") != "main"
                or not SHA.fullmatch(str(run.get("head_sha", "")))
                or type(run.get("run_attempt")) is not int or run["run_attempt"] != 1
                or run.get("actor", {}).get("login") != "chaonpu"
                or run.get("status") != "completed" or run.get("conclusion") != "success"):
            return hold("hold_evidence_run_unverified")
        if expected_run_id is not None and run["id"] != expected_run_id:
            return hold("hold_evidence_original_run_mismatch")
        # Never fall back to older green evidence after a failed/pending run.
        finished = timestamp(run.get("updated_at"))
        if not 0 <= (now - finished).total_seconds() <= 300:
            return hold("hold_evidence_stale_or_future")
        rid = run["id"]
        jobs = reader.get(f"/repos/{REPO}/actions/runs/{rid}/jobs?filter=latest&per_page=100")
        if (not isinstance(jobs, dict) or type(jobs.get("total_count")) is not int
                or not isinstance(jobs.get("jobs"), list)
                or not 1 <= jobs["total_count"] <= 100
                or jobs["total_count"] != len(jobs["jobs"])):
            return hold("hold_evidence_jobs_incomplete")
        expected_name = f"readiness-v1:{task}:{day}" + (":theoretical_catchup" if publication_mode != "formal" else "")
        matches = [j for j in jobs["jobs"] if isinstance(j, dict) and j.get("name") == expected_name]
        if len(matches) != 1:
            return hold("hold_evidence_dated_job_missing_or_ambiguous")
        job = matches[0]
        if (type(job.get("run_id")) is not int or job["run_id"] != rid
                or job.get("head_sha", run["head_sha"]) != run["head_sha"]
                or job.get("status") != "completed" or job.get("conclusion") != "success"
                or not isinstance(job.get("steps"), list)):
            return hold("hold_evidence_job_unverified")
        # Some REST job responses omit run_attempt; the original run is already
        # required to have attempt=1. Reject a conflicting known job attempt.
        if "run_attempt" in job and (type(job["run_attempt"]) is not int or job["run_attempt"] != 1):
            return hold("hold_evidence_job_unverified")
        live = [s for s in job["steps"] if isinstance(s, dict) and s.get("name") == STEP]
        light = [s for s in job["steps"] if isinstance(s, dict) and s.get("name") == LIGHT_STEP]
        existing = [s for s in job["steps"] if isinstance(s, dict) and s.get("name") == EXISTING_STEP]
        # Only the exact acknowledged US run can signal a read-only retry.
        # Unrelated queued cleanup steps do not affect complete proof.
        exact_us_run = task == "stock_us" and expected_run_id == rid
        def unpublished(steps):
            return not steps or (len(steps) == 1 and
                                 steps[0].get("status") in ("pending", "queued", "in_progress"))
        good = lambda step: step.get("status") == "completed" and step.get("conclusion") == "success"
        if expected_calendar_revision:
            if not re.fullmatch(r"[0-9a-f]{64}", expected_calendar_revision):
                return hold("hold_calendar_revision_invalid")
            calendar_steps = [s for s in job["steps"] if s.get("name") == "Attest calendar snapshot " + expected_calendar_revision]
            if len(calendar_steps) != 1 or not good(calendar_steps[0]):
                other_revision_attested = any(
                    s.get("name", "").startswith("Attest calendar snapshot ") and good(s)
                    for s in job["steps"] if isinstance(s, dict))
                if exact_us_run and unpublished(calendar_steps) and not other_revision_attested:
                    return hold("hold_evidence_steps_pending")
                return hold("hold_calendar_snapshot_not_attested")
        if len(live) != 1 or len(light) > 1 or len(existing) > 1:
            if exact_us_run and not live and len(light) <= 1 and len(existing) <= 1:
                return hold("hold_evidence_steps_pending")
            return hold("hold_evidence_attestation_step_unverified")
        already_current = bool(existing and good(existing[0]))
        light_ready = bool(light and good(light[0]))
        if already_current:
            if live[0].get("conclusion") != "skipped" or light_ready:
                return hold("hold_evidence_attestation_conflict")
            steps = existing
        elif light_ready:
            if live[0].get("conclusion") != "skipped" or (existing and good(existing[0])):
                return hold("hold_evidence_attestation_conflict")
            steps = light
        else:
            if not good(live[0]) or light_ready:
                if exact_us_run and (unpublished(live) or (live[0].get("conclusion") == "skipped"
                                     and (unpublished(light) or unpublished(existing)))):
                    return hold("hold_evidence_steps_pending")
                return hold("hold_evidence_attestation_step_unverified")
            steps = live
        observed = timestamp(steps[0].get("completed_at"))
        started = timestamp(run.get("run_started_at"))
        completed = timestamp(job.get("completed_at"))
        if not started <= observed <= completed <= finished <= now:
            return hold("hold_evidence_run_time_unverified")
        if not 0 <= (now - observed).total_seconds() <= 300:
            return hold("hold_evidence_stale_or_future")
        inputs = run.get("inputs")
        if inputs is not None and (not isinstance(inputs, dict)
                or inputs.get("business_date") not in ("", None, day)
                or inputs.get("publication_mode", "formal") != publication_mode
                or (not already_current
                    and inputs.get("readiness_profile", "full")
                        not in ("auto", "light" if light_ready else "full"))
                or (light_ready and inputs.get("readiness_profile") == "auto"
                    and not SHA.fullmatch(str(inputs.get("previous_verified_sha", ""))))):
            return hold("hold_evidence_run_inputs_conflict")
        if (isinstance(inputs, dict) and already_current
                and inputs.get("readiness_profile", "full") not in ("light", "full", "auto")):
            return hold("hold_evidence_run_inputs_conflict")
        if already_current:
            return {"evidenceStatus": "private_existing_state_run_and_dated_job_match",
                    "alreadyCurrent": True, "exchangeSessionVerified": True,
                    "marketDataReady": False, "selectionInputsVerified": True,
                    "sourceSha": run["head_sha"], "observedAt": observed.isoformat(),
                    "productionReady": False, "businessVerified": False}
        if light_ready:
            return {"evidenceStatus": "private_light_readiness_samples_and_dated_job_match",
                    "exchangeSessionVerified": True, "marketDataReady": False,
                    "selectionInputsVerified": False, "sourceSamplesReady": True,
                    "postRunValidationRequired": True,
                    "sourceSha": run["head_sha"], "observedAt": observed.isoformat(),
                    "productionReady": False}
        return {"evidenceStatus": "private_readiness_run_and_dated_job_match",
                "exchangeSessionVerified": True, "marketDataReady": True,
                "selectionInputsVerified": True, "sourceSamplesReady": False,
                "postRunValidationRequired": True, "sourceSha": run["head_sha"],
                "observedAt": observed.isoformat(), "productionReady": False}
    except HTTPError as exc:
        return hold("hold_private_readiness_workflow_missing_or_not_visible" if exc.code == 404
                    else "hold_evidence_permission_denied" if exc.code in (401, 403)
                    else "hold_evidence_unavailable")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return hold("hold_evidence_unavailable")
