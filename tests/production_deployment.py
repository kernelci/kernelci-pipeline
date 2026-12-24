"""Resolve production revisions for dashboard validation and forecast coverage."""

import argparse
import json
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta, timezone

CORE = "kernelci/kernelci-core"
APPLY_STEPS = (
    "Upgrade the production Helm releases",
    # Deployments before 2026-12-22. Runs in the history keep this name.
    "Deploy to production",
)
# The six-hour build timeout starts after the checkout has produced a build node.
DEFAULT_FORECAST_GRACE_HOURS = 7


def gh_json(*args):
    return json.loads(subprocess.check_output(["gh", *args], text=True))


def production_tag(jobs, component, refs):
    job_name = f"tag-{component}"
    job = next(
        (
            j
            for j in jobs
            if j["name"] == job_name and j["conclusion"] == "success"
        ),
        None,
    )
    if not job:
        raise ValueError(f"No successful {job_name} job in the deployment")

    # Each job creates its own timestamped tag. Failed deploys also leave tags.
    start, end = (
        datetime.fromisoformat(job[key].replace("Z", "+00:00")).strftime(
            "%Y%m%d%H%M%S"
        )
        for key in ("started_at", "completed_at")
    )
    matches = []
    for ref in refs:
        match = re.fullmatch(r"refs/tags/(production-(\d{14}))", ref["ref"])
        if match and start <= match[2] <= end:
            matches.append(match[1])
    if len(matches) != 1:
        raise ValueError(
            f"Expected one production tag for {job_name} in {start}..{end}, "
            f"found {matches}"
        )
    return matches[0]


def latest_deployment():
    runs = gh_json(
        "api",
        f"repos/{CORE}/actions/workflows/production.yml/runs"
        "?branch=main&status=success&per_page=1",
    )["workflow_runs"]
    if not runs:
        raise ValueError("No successful production deployment found")
    run = runs[0]
    jobs = list(
        pages(
            f"repos/{CORE}/actions/runs/{run['id']}/jobs?per_page=100", "jobs"
        )
    )

    return revisions(run, jobs)


def revisions(run, jobs):
    deployment = {"url": run["html_url"]}
    for component in ("pipeline", "core"):
        repo = f"repos/kernelci/kernelci-{component}"
        refs = gh_json("api", f"{repo}/git/matching-refs/tags/production-")
        tag = production_tag(jobs, component, refs)
        sha = gh_json("api", f"{repo}/commits/{tag}")["sha"]
        deployment[component] = {"tag": tag, "sha": sha}
    return deployment


def forecast_window(as_of, days, grace_hours=DEFAULT_FORECAST_GRACE_HOURS):
    """Maestro's checkout filters use UTC timestamps without an offset."""
    if as_of.utcoffset() is None or days <= 0 or grace_hours < 0:
        raise ValueError(
            "Expected a zoned timestamp, positive days and nonnegative grace"
        )
    until = as_of.astimezone(timezone.utc) - timedelta(hours=grace_hours)
    since = until - timedelta(days=days)
    return {
        key: stamp.replace(tzinfo=None).isoformat(timespec="seconds")
        for key, stamp in (("since", since), ("until", until))
    }


def pages(endpoint, key):
    for page in gh_json("api", "--paginate", "--slurp", endpoint):
        yield from page[key]


def successful_applies(jobs):
    for job in jobs:
        if job["name"] == "deploy-k8s-production":
            for step in job.get("steps", []):
                if (
                    step["name"] in APPLY_STEPS
                    and step["conclusion"] == "success"
                ):
                    yield step["completed_at"], job["run_attempt"]


def tag_jobs(jobs, attempt):
    # A retry of failed jobs can reuse tag jobs from an earlier attempt.
    return [
        j
        for j in sorted(jobs, key=lambda j: j["run_attempt"], reverse=True)
        if j["run_attempt"] <= attempt and j["name"].startswith("tag-")
    ]


def latest_possible_apply(run):
    # GitHub can update old runs after their job logs expire. A rerun can
    # start up to 30 days after creation and run for at most another 35 days.
    created = datetime.fromisoformat(run["created_at"])
    limit = (created + timedelta(days=65)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if run["status"] == "completed":
        return min(limit, run["updated_at"])
    return limit


def forecast_plan(as_of, days):
    window = forecast_window(as_of, days)
    since, until = (window[key] + "Z" for key in ("since", "until"))
    plan = {"as_of": as_of.isoformat(), "window": window}
    runs = pages(
        f"repos/{CORE}/actions/workflows/production.yml/runs?per_page=100",
        "workflow_runs",
    )
    candidates = defaultdict(list)

    for run in sorted(runs, key=latest_possible_apply, reverse=True):
        if latest_possible_apply(run) < max(candidates, default=""):
            break
        if run["head_branch"] != "main" or run["created_at"] >= until:
            continue
        jobs = list(
            pages(
                f"repos/{CORE}/actions/runs/{run['id']}/jobs?filter=all&per_page=100",
                "jobs",
            )
        )
        applies = list(successful_applies(jobs))
        if not jobs or (run["conclusion"] == "success" and not applies):
            return dict(
                plan,
                status="inconclusive",
                reason=f"Apply history unavailable for {run['html_url']}",
            )
        for completed, attempt in applies:
            if since < completed < until:
                return dict(
                    plan,
                    status="inconclusive",
                    reason=f"Production apply at {completed} within forecast window ({run['html_url']})",
                )
            if completed <= since:
                candidates[completed].append((run, jobs, attempt))

    if not candidates:
        return dict(
            plan,
            status="inconclusive",
            reason="No recorded production apply by window start",
        )
    completed = max(candidates)
    if len(candidates[completed]) > 1:
        return dict(
            plan,
            status="inconclusive",
            reason=f"Multiple production applies completed at {completed}",
        )
    run, jobs, attempt = candidates[completed][0]
    deployment = revisions(run, tag_jobs(jobs, attempt))
    deployment["applied_at"] = completed
    plan["deployment"] = deployment
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--forecast-as-of",
        type=datetime.fromisoformat,
        help="Original validation run creation time",
    )
    parser.add_argument("--days", type=float, default=1)
    args = parser.parse_args()
    result = (
        forecast_plan(args.forecast_as_of, args.days)
        if args.forecast_as_of
        else latest_deployment()
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
