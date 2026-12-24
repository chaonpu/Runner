"""Read-only check of the current Runner permit. Never authorize or repair a run."""
from datetime import date, datetime, timedelta, timezone
import json
import os
import time

from scheduler.probes import GitHubReadOnly
from scheduler.production_ports import PUBLIC, ReadOnlyPorts, need
from scheduler.production_registry import RegistryGuard
from scheduler.production_session import RUN_ID, SHA, WORKFLOWS

COORDINATORS = {"stock_a": "production-dispatch.yml", "stock_us": "stock-us.yml"}
LEASE_DURATION = timedelta(hours=6)  # Lease.arm
REGISTRATION_WINDOW = timedelta(minutes=5)  # readiness evidence lifetime


def check_switches(config, active=None, mode=None):
    tasks = config["tasks"]
    need(set(tasks) == {*WORKFLOWS, "android"}, "permit_task_set_invalid")
    need(config.get("dispatchEnabled") is (active is not None), "global_switch_mismatch")
    for name, spec in tasks.items():
        need(spec.get("enabledForDispatch") is (name == active), "task_switch_mismatch")
        if name in WORKFLOWS:
            need(spec.get("repo") == "chaonpu/Stock"
                 and spec.get("idempotencyScope") == "trade-date"
                 and spec.get("cloudWorkflow") == WORKFLOWS[name]
                 and spec.get("windowsWorkflow") == (WORKFLOWS[name] if name == active else None)
                 and spec.get("publicationMode") == (mode if name == active else None),
                 "permit_target_mismatch")


def inspect(config, state, read, now):
    """Inputs come from ReadOnlyPorts.load, including full registry validation."""
    if "activeLease" not in config:
        check_switches(config)
        return {"status": "closed"}

    lease = config["activeLease"]
    need(isinstance(lease, dict) and set(lease) == {
        "taskId", "publicationMode", "coordinatorRunId", "expiresAt", "restoreTask"
    } and lease["restoreTask"] == {"windowsWorkflow": None, "publicationMode": None},
         "permit_schema_invalid")
    key, mode, owner = lease["taskId"], lease["publicationMode"], lease["coordinatorRunId"]
    task, _, day = key.partition(":")
    need(task in COORDINATORS and date.fromisoformat(day).isoformat() == day
         and mode in ("formal", "theoretical_catchup")
         and type(owner) is int and RUN_ID.fullmatch(str(owner)), "permit_identity_invalid")
    check_switches(config, task, mode)
    expires = datetime.fromisoformat(lease["expiresAt"])
    need(expires.tzinfo is not None and now < expires <= now + LEASE_DURATION,
         "permit_expired_or_invalid")

    # Arm precedes reservation; hold/verified may precede finally: release().
    # Ignore unrelated history, but never accept a conflicting key or owner.
    rows = [row for row in state["tasks"] if row["id"] == key or row["coordinatorRunId"] == owner]
    if rows:
        row = rows[0]
        need(len(rows) == 1 and row["id"] == key and row["coordinatorRunId"] == owner
             and row["task"] == task and row.get("publicationMode") == mode
             and row["repo"] == "chaonpu/Stock" and row["workflow"] == WORKFLOWS[task]
             and SHA.fullmatch(row.get("sourceSha", "")), "permit_registry_mismatch")
    else:
        need(now - (expires - LEASE_DURATION) < REGISTRATION_WINDOW, "permit_registration_missing")

    run = read(f"{PUBLIC}/actions/runs/{owner}")
    need(run.get("id") == owner and run.get("repository", {}).get("full_name") == "chaonpu/Runner"
         and run.get("actor", {}).get("login") == "chaonpu"
         and run.get("event") == "workflow_dispatch" and run.get("head_branch") == "main"
         and run.get("path", "").split("@")[0] == ".github/workflows/" + COORDINATORS[task]
         and type(run.get("run_attempt")) is int and run["run_attempt"] == 1,
         "permit_owner_mismatch")
    if "inputs" in run:
        execute = run["inputs"].get("execute")
        need(execute is True or execute == "true", "permit_owner_preview")
    need(run.get("status") == "in_progress" and run.get("conclusion") is None,
         "permit_owner_inactive")
    return {"status": "active" if rows else "registering", "taskId": key, "coordinatorRunId": owner}


def audit(ports, read, *, clock=lambda: datetime.now(timezone.utc), sleep=time.sleep):
    # Load the pair at one current main SHA, never the possibly queued checkout.
    # A run can finish between reading its permit and querying Actions.
    for attempt in range(3):
        config, state, _ = ports.load()
        try:
            return inspect(config, state, read, clock())
        except RegistryGuard as exc:
            if str(exc) != "permit_owner_inactive" or attempt == 2:
                raise
            sleep(2)


def main():
    token = os.environ.get("GH_TOKEN", "")
    try:
        report = audit(ReadOnlyPorts({"GH_TOKEN": token}), GitHubReadOnly(token).get)
    except RegistryGuard as exc:
        print("::error title=调度许可核验失败::" + str(exc))
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        print("::error title=调度许可无法核验::" + type(exc).__name__)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
