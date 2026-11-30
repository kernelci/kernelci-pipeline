# SPDX-License-Identifier: LGPL-2.1-or-later
"""Move an evicted scheduler Job between contexts of its configured runtime."""

import copy
import datetime

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from k8s_evidence import timestamp

TARGET = "kernelci.org/failover-context"
SOURCE = "kernelci.org/failover-source-uid"
NODE = "kernelci.org/maestro-node"
API_TIMEOUT = (5, 20)


def evicted_pod(pod):
    return pod["phase"] == "Failed" and (
        pod["reason"] == "Evicted"
        or any(
            condition.get("type") == "DisruptionTarget"
            and condition.get("status") == "True"
            for condition in pod["conditions"]
        )
    )


def last_pod_disrupted(evidence, failed):
    """Use Job-owned evidence. An earlier eviction can precede a build failure."""
    if not failed:
        return False
    disrupted = {
        pod["name"]
        for pod in evidence.data["pods"].values()
        if evicted_pod(pod)
    }
    created = {}
    for event in evidence.events():
        reason = event["reason"]
        if event["scope"] == "pod" and reason in {
            "Evicted",
            "Preempted",
            "ScaleDown",
        }:
            disrupted.add(event["object"]["name"])
        if event["scope"] == "job" and reason == "SuccessfulCreate":
            prefix = "Created pod: "
            if event["message"].startswith(prefix) and event["last_seen"]:
                created[event["message"][len(prefix) :]] = event["last_seen"]
    # If every failed pod was disrupted we need no ordering information.
    if len(disrupted) == failed and not (created.keys() - disrupted):
        return True
    if len(created) != failed:
        return False
    last = max(created.values())
    return all(
        name in disrupted for name, when in created.items() if when == last
    )


def alternatives(node, contexts):
    if not isinstance(contexts, (list, tuple)):
        return []
    visited = {node["data"]["job_context"]}
    debug = node.get("debug") or {}
    for key in ("k8s_evictions", "k8s_failovers"):
        visited.update(attempt["context"] for attempt in debug.get(key, []))
    return [context for context in contexts if context not in visited]


def remaining_seconds(node, job):
    deadlines = []
    if node.get("timeout"):
        deadlines.append(
            datetime.datetime.fromisoformat(timestamp(node["timeout"]))
        )
    if job.spec.active_deadline_seconds and job.status.start_time:
        deadlines.append(
            job.status.start_time
            + datetime.timedelta(seconds=job.spec.active_deadline_seconds)
        )
    if not deadlines:
        return 0
    return int(
        (
            min(deadlines) - datetime.datetime.now(datetime.timezone.utc)
        ).total_seconds()
    )


def replacement_job(node, job, remaining):
    spec = copy.deepcopy(job.spec)
    # The API generates a fresh selector and controller labels for the new Job.
    spec.selector = None
    spec.manual_selector = None
    labels = (
        (spec.template.metadata.labels or {}) if spec.template.metadata else {}
    )
    for label in (
        "controller-uid",
        "job-name",
        "batch.kubernetes.io/controller-uid",
        "batch.kubernetes.io/job-name",
    ):
        labels.pop(label, None)
    # A staged Job cannot execute until Maestro points to it. Its deadline
    # still runs at parallelism zero, so abandoned staging Jobs expire.
    spec.parallelism = 0
    spec.active_deadline_seconds = remaining
    suffix = job.metadata.uid.replace("-", "")
    name = f"kci-{node['id']}-{suffix}"
    metadata = client.V1ObjectMeta(
        name=name, annotations={SOURCE: job.metadata.uid, NODE: node["id"]}
    )
    return client.V1Job(metadata=metadata, spec=spec)


def stage(batch, namespace, body):
    try:
        return batch.create_namespaced_job(
            namespace, body, _request_timeout=API_TIMEOUT
        )
    except ApiException as error:
        if error.status != 409:
            raise
    existing = batch.read_namespaced_job(
        body.metadata.name, namespace, _request_timeout=API_TIMEOUT
    )
    annotations = existing.metadata.annotations or {}
    if any(
        annotations.get(key) != value
        for key, value in body.metadata.annotations.items()
    ):
        raise ValueError(f"Unrelated Kubernetes Job named {body.metadata.name}")
    return existing


def rank_contexts(contexts, cluster, namespace, log):
    # Match initial scheduling's pending-pod heuristic. A bounded sample is
    # sufficient to prefer idle regions without listing every pod in each.
    loads = {}
    for context in contexts:
        try:
            _, core = cluster(context)
            page = core.list_namespaced_pod(
                namespace,
                field_selector="status.phase=Pending",
                limit=50,
                _request_timeout=API_TIMEOUT,
            )
            loads[context] = len(page.items)
        except Exception as error:
            log.warning(f"Cannot inspect failover context {context}: {error}")
    return sorted(loads, key=loads.get)


def prepare(node, job, contexts, cluster, namespace, log, remaining):
    """Stage a replacement and agree on one destination across scheduler replicas."""
    body = replacement_job(node, job, remaining)
    chosen = (job.metadata.annotations or {}).get(TARGET)
    if chosen:
        if chosen not in contexts:
            raise ValueError(
                f"Recorded failover context {chosen} is no longer eligible"
            )
        batch, _ = cluster(chosen)
        return chosen, stage(batch, namespace, body)

    for target in rank_contexts(contexts, cluster, namespace, log):
        try:
            batch, _ = cluster(target)
            new_job = stage(batch, namespace, body)
        except Exception as error:
            log.warning(f"Cannot stage replacement Job in {target}: {error}")
            continue
        # Concurrent monitors may stage candidates in different clusters.
        # Only the winner of this resource-version check may publish its Job.
        source, _ = cluster(node["data"]["job_context"])
        source.patch_namespaced_job(
            job.metadata.name,
            namespace,
            {
                "metadata": {
                    "resourceVersion": job.metadata.resource_version,
                    "annotations": {TARGET: target},
                }
            },
            _request_timeout=API_TIMEOUT,
        )
        return target, new_job
    raise RuntimeError(f"No reachable failover context for {job.metadata.name}")
