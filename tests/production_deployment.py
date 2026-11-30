"""Resolve the tags from the last successful production deployment."""

import json
import re
import subprocess
from datetime import datetime

CORE = "kernelci/kernelci-core"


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
        for key in ("startedAt", "completedAt")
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


def main():
    runs = gh_json(
        "api",
        f"repos/{CORE}/actions/workflows/production.yml/runs"
        "?branch=main&status=success&per_page=1",
    )["workflow_runs"]
    if not runs:
        raise ValueError("No successful production deployment found")
    run = runs[0]
    jobs = gh_json(
        "run", "view", str(run["id"]), "--repo", CORE, "--json", "jobs"
    )["jobs"]

    deployment = {"url": run["html_url"]}
    for component in ("pipeline", "core"):
        repo = f"repos/kernelci/kernelci-{component}"
        refs = gh_json("api", f"{repo}/git/matching-refs/tags/production-")
        tag = production_tag(jobs, component, refs)
        sha = gh_json("api", f"{repo}/commits/{tag}")["sha"]
        deployment[component] = {"tag": tag, "sha": sha}
    print(json.dumps(deployment))


if __name__ == "__main__":
    main()
