"""Independent test data. Never read a coordinator's live permit or task list."""


def idle_config():
    """Fresh copy of the closed allowlist at 94454a88, before any temporary permit."""
    return {
        "version": 1,
        "dispatchEnabled": False,
        "description": (
            "Public coordinator allowlists only private build/strategy workflow targets; "
            "public APK release is separate, repository-owned, and never dispatched "
            "with a private-repo token."
        ),
        "accounts": {
            "anwpustudent-lab": {
                "kind": "user",
                "includedMinutes": 2000,
                "billingSecret": "TEST_BILLING_READ_TOKEN",
                "actionsSecret": "TEST_ACTIONS_READ_TOKEN",
                "runnerSecret": "TEST_BILLING_READ_TOKEN"
            },
            "chaonpu": {
                "kind": "user",
                "includedMinutes": 2000,
                "billingSecret": "CHAONPU_BILLING_READ_TOKEN",
                "actionsSecret": "CHAONPU_ACTIONS_READ_TOKEN",
                "runnerSecret": "RUNNER_READ_TOKEN"
            }
        },
        "tasks": {
            "stock_a": {
                "kind": "strategy",
                "repo": "chaonpu/Stock",
                "cloudWorkflow": "run-a-share.yml",
                "windowsWorkflow": None,
                "runnerName": "ziwuxilv-stock-win",
                "estimatedMinutes": 120,
                "reserveMinutes": 200,
                "idempotencyScope": "trade-date",
                "enabledForDispatch": False
            },
            "stock_us": {
                "kind": "strategy",
                "repo": "chaonpu/Stock",
                "cloudWorkflow": "run-us.yml",
                "windowsWorkflow": None,
                "runnerName": "ziwuxilv-stock-win",
                "estimatedMinutes": 180,
                "reserveMinutes": 200,
                "idempotencyScope": "trade-date",
                "enabledForDispatch": False
            },
            "android": {
                "kind": "android",
                "repo": "anwpustudent-lab/Test",
                "cloudWorkflow": "android-cloud-verified.yml",
                "windowsWorkflow": "test-self-hosted.yml",
                "runnerName": "ziwuxilv-test-win",
                "signingRepo": "chaonpu/ziwuxilv-android",
                "signingCloudWorkflow": "cloud-signing-verified-handoff.yml",
                "signingWindowsWorkflow": "windows-signing-verified-handoff.yml",
                "signingRunnerName": "ziwuxilv-sign-win",
                "estimatedMinutes": 80,
                "reserveMinutes": 200,
                "idempotencyScope": "source-sha",
                "enabledForDispatch": False
            }
        }
    }


def idle_registry():
    """An idle coordinator may have past executions, including a closed Windows route."""
    return {
        "schema": 1,
        "description": "Synthetic public task history",
        "tasks": [{
            "id": "stock_us:2026-10-14",
            "task": "stock_us",
            "repo": "chaonpu/Stock",
            "workflow": "run-us.yml",
            "route": "windows",
            "coordinatorRunId": 90000000001,
            "runId": 90000000002,
            "sourceSha": "a" * 40,
            "status": "verified",
            "publicationMode": "formal",
            "createdAt": "2026-10-14T21:00:00+00:00",
            "updatedAt": "2026-10-14T21:05:00+00:00",
        }],
    }
