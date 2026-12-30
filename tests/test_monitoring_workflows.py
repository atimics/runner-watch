"""Keep frequent health probes separate from the full production browser sweep."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def _workflow(name: str) -> dict:
    # BaseLoader preserves GitHub's `on` key instead of treating it as YAML 1.1 true.
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def test_five_minute_uptime_preserves_all_http_probes_without_a_browser() -> None:
    workflow = _workflow("uptime.yml")
    assert set(workflow["on"]) == {"schedule", "workflow_dispatch"}
    assert workflow["on"]["schedule"] == [{"cron": "*/5 * * * *"}]
    jobs = workflow["jobs"]
    assert set(jobs) == {"monitor", "database"}
    disk_check = jobs["database"]["steps"][-1]
    assert disk_check["run"] == "python3 scripts/check-database-storage.py --app runner-watch-db"
    assert disk_check["env"]["FLY_API_TOKEN"] == "${{ secrets.FLY_DATABASE_API_TOKEN }}"
    backup = _workflow("backup.yml")["jobs"]["snapshot"]["steps"][-1]
    assert backup["env"]["FLY_API_TOKEN"] == disk_check["env"]["FLY_API_TOKEN"]
    assert jobs["database"]["timeout-minutes"] == "4"
    monitor = jobs["monitor"]
    assert monitor["timeout-minutes"] == "4"
    assert "strategy" not in monitor and "secrets." not in str(monitor)
    checkout, probes = monitor["steps"]
    assert checkout["with"]["persist-credentials"] == "false"
    assert probes["if"] == "${{ !cancelled() }}"
    assert probes["shell"] == "bash"
    assert "export SMOKE_ATTEMPTS=3" in probes["run"]
    assert (
        'timeout 120 curl --fail --silent --show-error --max-time 15 --retry 2 --retry-delay 5 "$1"'
        in probes["run"]
    )
    for job in jobs.values():
        assert "if" not in job and "continue-on-error" not in job
        for step in job["steps"]:
            if step is not probes:
                assert "if" not in step
            assert "continue-on-error" not in step
            assert "test-live-screens" not in step.get("run", "")
            assert "setup-uv" not in step.get("uses", "")


PROBES = {
    "https://runners.rati.chat/health/workers": "Check worker and trainer health",
    "https://runners.rati.chat/health/data": "Check feed freshness (runners)",
    "https://sports.rati.chat/health/data": "Check feed freshness (sports)",
    "https://runners.rati.chat": "Check production (runners)",
    "https://sports.rati.chat": "Check production (sports)",
}


@pytest.mark.parametrize("failed", ["", "*", *PROBES])
def test_probes_are_independent_and_report_each_failure(tmp_path: Path, failed: str) -> None:
    command = _workflow("uptime.yml")["jobs"]["monitor"]["steps"][-1]["run"]
    (tmp_path / "scripts").mkdir()
    for name in ("timeout", "scripts/smoke-production"):
        stub = tmp_path / name
        stub.write_text(
            '#!/bin/sh\nfor url do :; done\necho "$url" >> checks\n'
            'printf x\ntest "$FAILED" != "*" && test "$url" != "$FAILED"\n'
        )
        stub.chmod(0o700)
    result = subprocess.run(
        ["/bin/bash", "-eo", "pipefail", "-c", command],
        env=dict(os.environ, PATH=str(tmp_path), FAILED=failed),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert sorted((tmp_path / "checks").read_text().splitlines()) == sorted(PROBES)
    assert result.returncode == (1 if failed else 0)
    assert result.stdout.startswith("x" * len(PROBES))
    for url in PROBES:
        if "/health/" in url:
            assert (f"Health probe failed: {url}" in result.stderr) == (failed in ("*", url))
    errors = [label for url, label in PROBES.items() if failed in ("*", url)]
    assert result.stdout.count("::error") == len(errors)
    for label in errors:
        assert f"\n::error title={label}::Production probe failed\n" in result.stdout


def test_hourly_screens_keep_manual_route_and_failure_evidence() -> None:
    workflow = _workflow("production-screens.yml")
    # No push, workflow_run or deployment_status trigger: Fly already covers deploys.
    assert set(workflow["on"]) == {"schedule", "workflow_dispatch"}
    assert workflow["on"]["schedule"] == [{"cron": "17 * * * *"}]
    steps = workflow["jobs"]["screens"]["steps"]
    assert any(step.get("uses", "").startswith("astral-sh/setup-uv@") for step in steps)
    render_steps = [step for step in steps if step.get("run") == "scripts/test-live-screens"]
    assert len(render_steps) == 1
    # Use the same full suite and its strict defaults; don't suppress failures.
    assert "env" not in render_steps[0]
    assert "if" not in render_steps[0]
    assert "continue-on-error" not in render_steps[0]
    artifact = next(step for step in steps if step.get("name") == "Save failure screenshots")
    assert artifact["if"] == "failure()"
    assert artifact["with"]["path"] == "test-results/live-screens"
    assert artifact["uses"].startswith("actions/upload-artifact@")


def test_monitoring_workflows_cannot_cancel_each_other() -> None:
    uptime = _workflow("uptime.yml")
    screens = _workflow("production-screens.yml")
    assert uptime["concurrency"]["group"] != screens["concurrency"]["group"]
    for workflow in (uptime, screens):
        assert workflow["permissions"] == {"contents": "read"}
        assert workflow["concurrency"]["cancel-in-progress"] == "false"
        for job in workflow["jobs"].values():
            assert 0 < int(job["timeout-minutes"]) <= 4


def test_post_deploy_screens_remain_a_single_rollback_gate() -> None:
    deploy = _workflow("fly.yml")["jobs"]["deploy"]
    assert deploy["if"] == "github.event_name != 'pull_request' && github.ref == 'refs/heads/main'"
    steps = deploy["steps"]
    render_steps = [step for step in steps if step.get("run") == "scripts/test-live-screens"]
    assert len(render_steps) == 1
    screens = render_steps[0]
    assert screens["id"] == "screens"
    assert screens["if"] == "steps.deploy.outcome == 'success' && steps.smoke.outcome == 'success'"
    assert screens["env"] == {"LIVE_SCREEN_FAILURE_MS": "5000", "LIVE_SCREEN_RETRIES": "4"}
    for name in ("Roll back failed release", "Report failed release"):
        step = next(step for step in steps if step.get("name") == name)
        assert "steps.screens.outcome == 'failure'" in step["if"]
    artifact = next(step for step in steps if step.get("name") == "Save failure screenshots")
    assert artifact["if"] == "always() && steps.screens.outcome == 'failure'"
    assert artifact["with"]["path"] == "test-results/live-screens"
