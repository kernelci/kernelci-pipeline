"""The validator must use the tags created by the selected deployment."""

from datetime import datetime

import pytest

import production_deployment as resolver

JOBS = [
    {
        "name": "tag-core",
        "conclusion": "success",
        "started_at": "2026-11-25T23:59:58Z",
        "completed_at": "2026-11-26T00:00:10Z",
    }
]


def test_only_tag_from_deploy_job():
    refs = [
        {"ref": "refs/tags/production-20261125235957"},
        {"ref": "refs/tags/production-20261126000001"},
        {"ref": "refs/tags/production-20261126000002-rc"},
        {"ref": "refs/tags/production-20261126000011"},
    ]
    assert (
        resolver.production_tag(JOBS, "core", refs)
        == "production-20261126000001"
    )


@pytest.mark.parametrize("times", [[], ["20261125235958", "20261126000010"]])
def test_missing_or_ambiguous_tag(times):
    refs = [{"ref": f"refs/tags/production-{timestamp}"} for timestamp in times]
    with pytest.raises(ValueError, match="Expected one production tag"):
        resolver.production_tag(JOBS, "core", refs)


AS_OF = datetime.fromisoformat("2026-11-25T10:00:00+00:00")


def deploy(run_id, created, applied, step="Deploy to production"):
    run = {
        "id": run_id,
        "html_url": f"https://github.com/{resolver.CORE}/actions/runs/{run_id}",
        "head_branch": "main",
        "status": "completed",
        "conclusion": "success",
        "created_at": created,
        "updated_at": applied,
    }
    jobs = [
        {
            "name": "deploy-k8s-production",
            "run_attempt": 1,
            "steps": [
                {
                    "name": step,
                    "conclusion": "success",
                    "completed_at": applied,
                }
            ],
        }
    ]
    return run, jobs


def mock_history(monkeypatch, history):
    def pages(endpoint, key):
        if key == "workflow_runs":
            return [run for run, _ in history]
        return next(
            jobs for run, jobs in history if f"/runs/{run['id']}/" in endpoint
        )

    monkeypatch.setattr(resolver, "pages", pages)
    monkeypatch.setattr(
        resolver, "revisions", lambda run, jobs: {"url": run["html_url"]}
    )


def test_forecast_uses_original_run_and_apply_time(monkeypatch):
    previous = deploy(1, "2026-11-23T02:00:00Z", "2026-11-23T03:00:00Z")
    # The new deployment started before the cutoff but only applied at 08:00.
    morning = deploy(2, "2026-11-25T02:00:00Z", "2026-11-25T08:00:00Z")
    history = [previous, morning]
    mock_history(monkeypatch, history)
    original = resolver.forecast_plan(AS_OF, 1)
    assert original["window"] == {
        "since": "2026-11-24T03:00:00",
        "until": "2026-11-25T03:00:00",
    }
    assert original["deployment"]["url"] == previous[0]["html_url"]
    history.append(deploy(3, "2026-11-26T11:00:00Z", "2026-11-26T12:00:00Z"))
    assert resolver.forecast_plan(AS_OF, 1) == original


@pytest.mark.parametrize(
    "applied,expected_id",
    [
        (
            "2026-11-24T03:00:00Z",
            2,
        ),  # Start boundary belongs to the new revision.
        ("2026-11-24T03:00:01Z", None),
        ("2026-11-25T03:00:00Z", 1),  # The query excludes the cutoff.
    ],
)
def test_rollout_boundaries(monkeypatch, applied, expected_id):
    history = [
        deploy(1, "2026-11-23T02:00:00Z", "2026-11-23T03:00:00Z"),
        deploy(2, "2026-11-24T02:00:00Z", applied),
    ]
    mock_history(monkeypatch, history)
    plan = resolver.forecast_plan(AS_OF, 1)
    if expected_id is None:
        assert plan["status"] == "inconclusive"
        assert applied in plan["reason"]
        assert "deployment" not in plan
    else:
        assert (
            plan["deployment"]["url"] == history[expected_id - 1][0]["html_url"]
        )


def test_helm_deployment_after_manifest_deployment(monkeypatch):
    history = [
        deploy(1, "2026-11-22T02:00:00Z", "2026-11-22T03:00:00Z"),
        deploy(
            2,
            "2026-11-23T02:00:00Z",
            "2026-11-23T03:00:00Z",
            step="Upgrade the production Helm releases",
        ),
    ]
    mock_history(monkeypatch, history)
    plan = resolver.forecast_plan(AS_OF, 1)
    assert plan["deployment"]["url"] == history[1][0]["html_url"]


def test_no_known_baseline(monkeypatch):
    mock_history(monkeypatch, [])
    assert resolver.forecast_plan(AS_OF, 1)["status"] == "inconclusive"


def test_old_run_metadata_updated_after_job_logs_expired(monkeypatch):
    expired, _ = deploy(1, "2026-05-01T15:00:00Z", "2026-05-01T16:00:00Z")
    expired["updated_at"] = "2026-12-01T06:00:00Z"
    current = deploy(2, "2026-11-23T02:00:00Z", "2026-11-23T03:00:00Z")
    mock_history(monkeypatch, [(expired, []), current])
    assert (
        resolver.forecast_plan(AS_OF, 1)["deployment"]["url"]
        == current[0]["html_url"]
    )


def test_simultaneous_applies_have_no_known_order(monkeypatch):
    applied = "2026-11-23T03:00:00Z"
    mock_history(
        monkeypatch,
        [
            deploy(1, "2026-11-23T01:00:00Z", applied),
            deploy(2, "2026-11-23T02:00:00Z", applied),
        ],
    )
    assert resolver.forecast_plan(AS_OF, 1)["status"] == "inconclusive"


def test_apply_succeeded_even_if_notification_failed(monkeypatch):
    run, jobs = deploy(1, "2026-11-23T02:00:00Z", "2026-11-23T03:00:00Z")
    run["conclusion"] = "failure"
    mock_history(monkeypatch, [(run, jobs)])
    assert (
        resolver.forecast_plan(AS_OF, 1)["deployment"]["url"] == run["html_url"]
    )


def test_retried_apply_uses_only_tags_available_at_that_attempt():
    jobs = [
        dict(JOBS[0], run_attempt=1),
        dict(JOBS[0], run_attempt=3),
        dict(JOBS[0], name="tag-pipeline", run_attempt=2),
    ]
    assert resolver.tag_jobs(jobs, 2) == [jobs[2], jobs[0]]
