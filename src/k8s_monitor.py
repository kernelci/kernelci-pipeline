#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""Reconcile running pipeline nodes with their Kubernetes Jobs."""

import collections
import datetime
import json
import pathlib
import tempfile
import time
from contextlib import ExitStack
from urllib.parse import urljoin

import kernelci.storage
import requests
from kernelci.storage.backend import StorageBackend
from kubernetes import client, config

import k8s_failover
from k8s_evidence import (
    EventIndex,
    Evidence,
    EvidenceStore,
    event_details,
    timestamp,
    utc_now,
)

API_TIMEOUT = k8s_failover.API_TIMEOUT
LOG_LIMIT_BYTES = 4 * 1024 * 1024
# Diagnostic uploads should fail and be retried by the next monitor poll,
# rather than spend up to 26 minutes in the normal artifact upload retries.
UPLOAD_TIMEOUT = (5, 30)
UPLOAD_ATTEMPTS = 2
UPLOAD_RETRY_DELAY = 2
EVENT_PAGE_SIZE = 200
MAX_EVENT_PAGES = 10
MAX_EVENT_BYTES = 4 * 1024 * 1024
EVENT_QUERY_SECONDS = 30


class MonitorStorageBackend(StorageBackend):
    """HTTP diagnostic uploads with a short network timeout and retry budget."""

    def _upload(self, file_paths, dest_path):
        for attempt in range(UPLOAD_ATTEMPTS):
            try:
                with ExitStack() as stack:
                    files = {
                        f"file{i}": (dst, stack.enter_context(open(src, "rb")))
                        for i, (src, dst) in enumerate(file_paths)
                    }
                    response = stack.enter_context(
                        requests.post(
                            urljoin(self.config.api_url, "upload"),
                            headers={"Authorization": self.credentials},
                            data={"path": dest_path},
                            files=files,
                            timeout=UPLOAD_TIMEOUT,
                        )
                    )
                    response.raise_for_status()
                return
            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.HTTPError,
            ) as error:
                if isinstance(error, requests.exceptions.HTTPError):
                    if error.response is None or not (
                        500 <= error.response.status_code < 600
                    ):
                        raise
                if attempt + 1 == UPLOAD_ATTEMPTS:
                    raise
                time.sleep(UPLOAD_RETRY_DELAY)


def get_monitor_storage(storage_config, credentials):
    """Give the monitor its own storage client and HTTP upload retry budget."""
    if storage_config.storage_type == "backend":
        return MonitorStorageBackend(storage_config, credentials)
    return kernelci.storage.get_storage(storage_config, credentials)


def job_outcome(job, pods):
    """Return a reconciliation error, or None while execution can continue.

    A failed attempt is not a failed Job: the controller may retry it. Likewise,
    Pending pods must not be treated as missing or failed. A successful Job
    without a pipeline result is incomplete, never an inferred kernel pass.
    """
    if job is not None and job.status is not None:
        for condition in job.status.conditions or []:
            if condition.status != "True":
                continue
            if condition.type == "Failed":
                return "k8s_job_failed", condition.reason or "Job failed"
            if condition.type == "Complete":
                return "k8s_result_missing", "Job completed without a result"
    if any(
        pod.status.phase in ("Pending", "Running", "Unknown") for pod in pods
    ):
        return None
    if job is None:
        return "k8s_job_missing", "Job disappeared from the cluster"
    if not pods:
        return "k8s_pod_missing", "Job has no pods"
    # Let the Job controller settle/retry rather than infer failure from an
    # individual pod, even if every currently visible attempt has terminated.
    return None


def pod_details(pod):
    """Diagnostic status only; never upload pod specs containing credentials."""
    statuses = (pod.status.init_container_statuses or []) + (
        pod.status.container_statuses or []
    )
    return {
        "name": pod.metadata.name,
        "uid": pod.metadata.uid,
        "node": pod.spec.node_name,
        "phase": pod.status.phase,
        "reason": pod.status.reason,
        "message": pod.status.message,
        "conditions": [c.to_dict() for c in pod.status.conditions or []],
        "containers": [
            {
                "name": status.name,
                "restart_count": status.restart_count,
                "state": status.state.to_dict() if status.state else None,
                "last_state": status.last_state.to_dict()
                if status.last_state
                else None,
            }
            for status in statuses
        ],
    }


class K8sMonitor:
    """Polling worker owned by the Kubernetes scheduler, not a service."""

    def __init__(
        self,
        api,
        storage,
        log,
        runtime_contexts,
        heartbeat,
        evidence_dir="logs/k8s-evidence",
    ):
        self._api = api
        self._storage = storage
        self.log = log
        self._owner = self._api.user.whoami()["username"]
        self._runtime_contexts = runtime_contexts
        self._heartbeat = heartbeat
        self._clients = {}
        self._observations = {}
        self._evidence = EvidenceStore(evidence_dir)
        self._namespace = "default"
        self._grace_seconds = 120

    def _cluster(self, context):
        if context not in self._clients:
            # Isolated ApiClients avoid changing the scheduler's/global context.
            self._clients[context] = config.new_client_from_config(
                context=context
            )
        api_client = self._clients[context]
        return client.BatchV1Api(api_client), client.CoreV1Api(api_client)

    def close(self):
        for api_client in self._clients.values():
            api_client.close()

    def _eligible(self, node):
        data = node.get("data", {})
        return (
            node.get("owner") == self._owner
            and node.get("state") == "running"
            and node.get("result") is None
            and data.get("platform") == "kubernetes"
            and data.get("runtime") in self._runtime_contexts
            and bool(data.get("job_id"))
            and bool(data.get("job_context"))
        )

    def poll(self):
        self._heartbeat("finding running Kubernetes nodes")
        groups = collections.defaultdict(list)
        live_ids = set()
        for node in self._api.node.find(
            {
                "owner": self._owner,
                "state": "running",
                "data.platform": "kubernetes",
            }
        ):
            if self._eligible(node):
                groups[node["data"]["job_context"]].append(node)
                live_ids.add(node["id"])
        for node_id in set(self._observations) - live_ids:
            self._observations.pop(node_id)
        try:
            self._evidence.prune(live_ids)
        except OSError as error:
            self.log.warning(f"Cannot prune Kubernetes evidence: {error}")
        for context, nodes in groups.items():
            self._poll_cluster(context, nodes)

    def _poll_cluster(self, context, nodes):
        self._heartbeat(f"inspecting Kubernetes cluster {context}")
        try:
            batch, core = self._cluster(context)
            jobs = self._list_items(batch.list_namespaced_job)
            pods = self._list_items(core.list_namespaced_pod)
        except Exception as error:
            # A failed/unauthorized/incomplete query is not evidence of absence.
            self.log.warning(
                f"Cannot inspect Kubernetes cluster {context}: {error}"
            )
            for node in nodes:
                self._observations.pop(node["id"], None)
            return
        by_job = {job.metadata.name: job for job in jobs}
        by_pod = collections.defaultdict(list)
        for pod in pods:
            name = (pod.metadata.labels or {}).get("job-name")
            if name:
                by_pod[name].append(pod)
        events, event_error = self._events(core)
        for node in nodes:
            self._heartbeat(f"checking Kubernetes node {node['id']}")
            try:
                self._check(node, by_job, by_pod, core, events, event_error)
            except Exception:
                # One upload or node update must not prevent other reconciliation.
                self.log.traceback()

    def _events(self, core):
        events = []
        continuation = None
        size = 0
        deadline = time.monotonic() + EVENT_QUERY_SECONDS
        try:
            for _ in range(MAX_EVENT_PAGES):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self._limited_events(events, "time budget")
                self._heartbeat("listing Kubernetes events")
                page = core.list_namespaced_event(
                    self._namespace,
                    limit=EVENT_PAGE_SIZE,
                    _continue=continuation,
                    _request_timeout=(min(5, remaining), min(20, remaining)),
                )
                for raw in page.items[:EVENT_PAGE_SIZE]:
                    event = event_details(raw)
                    size += len(
                        json.dumps(event, ensure_ascii=False).encode("utf-8")
                    )
                    if size > MAX_EVENT_BYTES:
                        return self._limited_events(events, "byte budget")
                    events.append(event)
                token = page.metadata._continue if page.metadata else None
                if not token:
                    return EventIndex(events), None
                if token == continuation:
                    raise RuntimeError(
                        "Kubernetes event pagination did not advance"
                    )
                continuation = token
            return self._limited_events(events, "page budget")
        except Exception as error:
            # Events are best effort; missing RBAC or expired events must not
            # prevent job reconciliation or discard previously saved evidence.
            message = f"{type(error).__name__}: {error}"[:2000]
            self.log.warning(f"Cannot inspect Kubernetes events: {message}")
            return EventIndex(events), message

    def _limited_events(self, events, budget):
        message = f"Event collection truncated: {budget} exhausted"
        self.log.warning(message)
        return EventIndex(events), message

    def _list_items(self, method):
        items = []
        continuation = None
        while True:
            self._heartbeat("listing Kubernetes namespace resources")
            page = method(
                self._namespace,
                limit=500,
                _continue=continuation,
                _request_timeout=API_TIMEOUT,
            )
            items.extend(page.items)
            token = page.metadata._continue if page.metadata else None
            if not token:
                return items
            if token == continuation:
                raise RuntimeError("Kubernetes pagination did not advance")
            continuation = token

    def _check(self, node, jobs, pods, core, events=(), event_error=None):
        job_name = node["data"]["job_id"]
        job = jobs.get(job_name)
        if job and self._staged(node, job):
            self._start_replacement(node, job)
            return
        candidates = pods.get(job_name, [])
        evidence = self._load_evidence(node, job.metadata.uid if job else None)
        attempts = self._owned_pods(evidence, candidates, job_name)
        self._capture(evidence, attempts, events, event_error)
        # Keep the existing grace behavior while the Job is missing: a live
        # label-matched pod delays the verdict even if its owner is uncertain.
        outcome = job_outcome(job, attempts if job is not None else candidates)
        if outcome == ("k8s_job_failed", "BackoffLimitExceeded") and any(
            pod.status.phase not in ("Failed", "Succeeded") for pod in attempts
        ):
            # Some older controllers publish Failed before every pod has stopped.
            outcome = None
        if outcome is None:
            self._observations.pop(node["id"], None)
            return
        # Require at least two successful observations separated by a grace
        # period, also after restart. This covers submission/controller delay
        # and gives in-flight result publication time to complete.
        signature = (
            node["data"]["job_context"],
            job_name,
            evidence.data["job_uid"],
            outcome[0],
        )
        previous = self._observations.get(node["id"])
        now = time.monotonic()
        if previous is None or previous[0] != signature:
            self._observations[node["id"]] = (signature, now)
            return
        if now - previous[1] < self._grace_seconds:
            return
        current = self._current(node)
        if current is None:
            self._observations.pop(node["id"], None)
            return
        artifacts = self._diagnostics(
            current, job, attempts, core, outcome, evidence
        )
        # Uploads may take time. Preserve a build result that arrived meanwhile.
        current = self._current(node)
        if current is None:
            self._observations.pop(node["id"], None)
            return
        if outcome == (
            "k8s_job_failed",
            "BackoffLimitExceeded",
        ) and self._record_eviction(current, job, evidence, artifacts):
            if self._failover(current, job):
                self._observations.pop(node["id"], None)
                return
        current.setdefault("artifacts", {}).update(artifacts)
        # The API accepts a fixed error-code enum. Keep the Kubernetes-specific
        # outcome in the message and diagnostics, not in that enum field.
        current["data"].update(
            error_code="Infrastructure",
            error_msg=f"{outcome[0]}: {outcome[1]}",
        )
        current.update(state="done", result="incomplete")
        self._api.node.update(current)
        self._observations.pop(node["id"], None)
        self.log.warning(
            f"{node['id']} {job_name}: {outcome[0]} ({outcome[1]})"
        )

    @staticmethod
    def _staged(node, job):
        annotations = job.metadata.annotations or {}
        conditions = job.status.conditions if job.status else []
        return (
            job.spec is not None
            and job.spec.parallelism == 0
            and annotations.get(k8s_failover.NODE) == node["id"]
            and bool(annotations.get(k8s_failover.SOURCE))
            and not any(
                c.type in ("Complete", "Failed", "FailureTarget")
                and c.status == "True"
                for c in conditions or []
            )
        )

    def _start_replacement(self, node, job):
        if self._current(node) is None:
            return
        batch, _ = self._cluster(node["data"]["job_context"])
        batch.patch_namespaced_job(
            job.metadata.name,
            self._namespace,
            {
                "metadata": {"resourceVersion": job.metadata.resource_version},
                "spec": {"parallelism": 1},
            },
            _request_timeout=API_TIMEOUT,
        )

    def _record_eviction(self, node, job, evidence, artifacts):
        """Persist the source attempt even if placement fails or the node later passes."""
        debug = node.get("debug") or {}
        history = debug.get("k8s_evictions", [])
        context = node["data"]["job_context"]
        if any(
            a["context"] == context and a["job_uid"] == job.metadata.uid
            for a in history
        ):
            return True
        if not k8s_failover.last_pod_disrupted(evidence, job.status.failed):
            return False
        failed = next(
            c
            for c in job.status.conditions
            if c.type == "Failed" and c.status == "True"
        )
        history.append(
            {
                "context": context,
                "job_id": job.metadata.name,
                "job_uid": job.metadata.uid,
                "failed_at": timestamp(failed.last_transition_time)
                or utc_now(),
                "artifacts": artifacts,
            }
        )
        debug["k8s_evictions"] = history
        node["debug"] = debug
        self._api.node.update(node, noevent=True)
        return True

    def _failover(self, node, job):
        data = node["data"]
        contexts = k8s_failover.alternatives(
            node, self._runtime_contexts[data["runtime"]]
        )
        if (
            not contexts
            or not job.metadata.name.startswith(f"kci-{node['id']}-")
            or not job.spec
            or job.spec.parallelism != 1
            or job.spec.completions != 1
        ):
            return False
        remaining = k8s_failover.remaining_seconds(node, job)
        if remaining <= 0:
            return False
        target, replacement = k8s_failover.prepare(
            node,
            job,
            contexts,
            self._cluster,
            self._namespace,
            self.log,
            remaining,
        )
        current = self._current(node)
        if current is None:
            return True
        current["data"].update(
            job_context=target, job_id=replacement.metadata.name
        )
        self._api.node.update(current)
        self.log.info(
            f"{node['id']}: rescheduled {job.metadata.name} from {data['job_context']} "
            f"to {target} as {replacement.metadata.name}"
        )
        if self._staged(current, replacement):
            self._start_replacement(current, replacement)
        return True

    @staticmethod
    def _owned_pods(evidence, pods, job_name):
        by_owner = collections.defaultdict(list)
        for pod in pods:
            for ref in pod.metadata.owner_references or []:
                if ref.kind == "Job" and ref.name == job_name and ref.uid:
                    by_owner[ref.uid].append(pod)

        # Job and Pod lists are separate reads. A pod can identify its Job
        # before we see it or after deletion, even across a monitor restart.
        if not evidence.data["job_uid"] and len(by_owner) == 1:
            evidence.set_job(next(iter(by_owner)))
        return by_owner.get(evidence.data["job_uid"], [])

    def _load_evidence(self, node, uid):
        try:
            return self._evidence.get(node, self._namespace, uid)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            RecursionError,
        ) as error:
            self.log.warning(f"Cannot load Kubernetes evidence: {error}")
            evidence = Evidence(node, self._namespace, uid)
            self._evidence.remember(node["id"], evidence)
            return evidence

    def _capture(self, evidence, pods, events, event_error):
        for pod in pods:
            evidence.observe_pod(pod_details(pod))
        evidence.observe_events(events, event_error)
        try:
            self._evidence.save(evidence)
        except OSError as error:
            self.log.warning(f"Cannot checkpoint Kubernetes evidence: {error}")

    def _current(self, original):
        node = self._api.node.get(original["id"])
        if not node or not self._eligible(node):
            return None
        for field in ("job_id", "job_context"):
            if node["data"][field] != original["data"][field]:
                return None
        return node

    def _diagnostics(self, node, job, pods, core, outcome, evidence):
        observed_pods = evidence.observed_pods()
        status = {
            "observed": datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat(),
            "node_id": node["id"],
            "context": node["data"]["job_context"],
            "namespace": self._namespace,
            "job_name": node["data"]["job_id"],
            "error_code": outcome[0],
            "error_msg": outcome[1],
            "job_status": job.status.to_dict() if job is not None else None,
            "pods": [pod_details(pod) for pod in pods],
            "previously_observed_pods": observed_pods,
            "event_query_error": evidence.data["event_query_error"],
            "history_truncated": evidence.data["truncated"],
        }
        logs = [f"{outcome[0]}: {outcome[1]}\n"]
        logs.extend(evidence.summary(observed_pods))
        for pod in pods:
            statuses = (pod.status.init_container_statuses or []) + (
                pod.status.container_statuses or []
            )
            for container in statuses:
                self._pod_logs(core, pod, container, logs)
        if not pods:
            logs.append(
                "No pods remain; container logs are unavailable through "
                "the Kubernetes API.\n"
            )
        # Upload diagnostics before finishing the node. On storage failure the
        # next poll retries while Kubernetes still retains its Job and pods.
        with tempfile.TemporaryDirectory() as directory:
            paths = {
                "kubernetes_log": ("kubernetes.log", "\n".join(logs)),
                "kubernetes_status": (
                    "kubernetes-status.json",
                    json.dumps(status, indent=2, default=str),
                ),
                "kubernetes_events": (
                    "kubernetes-events.json",
                    json.dumps(evidence.events(), indent=2, default=str),
                ),
            }
            artifacts = {}
            destination = f"{node['name']}-{node['id']}/kubernetes"
            if outcome == ("k8s_job_failed", "BackoffLimitExceeded") or (
                node.get("debug") or {}
            ).get("k8s_evictions"):
                destination += f"/{node['data']['job_id']}"
            for key, (filename, content) in paths.items():
                self._heartbeat(f"uploading {filename} for {node['id']}")
                path = pathlib.Path(directory, filename)
                path.write_text(content, encoding="utf-8")
                url = self._storage.upload_single(
                    (str(path), filename), destination
                )
                if not url:
                    raise RuntimeError(
                        f"No artifact URL returned for {filename}"
                    )
                artifacts[key] = url
            return artifacts

    def _pod_logs(self, core, pod, container, logs):
        for previous in [False, True] if container.restart_count else [False]:
            self._heartbeat(f"fetching logs for pod {pod.metadata.name}")
            logs.append(
                f"--- pod={pod.metadata.name} container={container.name} "
                f"previous={previous} (tail, up to {LOG_LIMIT_BYTES} bytes) ---"
            )
            try:
                response = core.read_namespaced_pod_log(
                    pod.metadata.name,
                    self._namespace,
                    container=container.name,
                    previous=previous,
                    timestamps=True,
                    tail_lines=10000,
                    limit_bytes=LOG_LIMIT_BYTES,
                    _request_timeout=API_TIMEOUT,
                    _preload_content=False,
                )
                try:
                    logs.append(response.data.decode("utf-8", "replace"))
                finally:
                    response.close()
                    response.release_conn()
            except Exception as error:
                # Evicted/deleted pods and containers that never started may
                # have no logs. Keep the termination status and explain the gap.
                logs.append(f"Logs unavailable: {error}")
