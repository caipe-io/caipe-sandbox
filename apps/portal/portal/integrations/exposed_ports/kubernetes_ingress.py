"""Manage exact-host networking.k8s.io/v1 Ingresses for exposed ports."""

import logging

from kubernetes import client
from kubernetes.client import ApiException
from urllib3.exceptions import HTTPError

from . import profile

API_ERRORS = (ApiException, HTTPError)
LABEL = "sandbox.caipe.io/preview-id"
INSTANCE = "sandbox.caipe.io/preview-instance"


def route_metadata(record, settings, entry):
    return {
        "name": f"preview-{record.id.hex}-{entry['slot']}",
        "namespace": settings.portal_namespace,
        "labels": {
            LABEL: str(record.id),
            "sandbox.caipe.io/preview-attachment": entry["ownership"],
            INSTANCE: settings.portal_service_account,
        },
    }


def desired_route(record, platform, settings, entry):
    route = platform.selected(entry)
    host = profile.hostname(record, route, entry["slot"], entry)
    hosts = [host]
    if entry.get("pending_hostname"):
        hosts.append(entry["pending_hostname"])
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": route_metadata(record, settings, entry),
        "spec": {
            "ingressClassName": route.className,
            "tls": [{"hosts": hosts, "secretName": route.tlsSecret}],
            "rules": [
                {
                    "host": host,
                    "http": {
                        "paths": [
                            {
                                "path": "/",
                                "pathType": "Prefix",
                                "backend": {
                                    "service": {
                                        "name": settings.portal_service_account,
                                        "port": {"number": 8000},
                                    }
                                },
                            }
                        ]
                    },
                } for host in hosts
            ],
        },
    }


def compare_route(api, entry, live, expected):
    labels = live.metadata.labels or {}
    if entry["object_uid"] and entry["object_uid"] != live.metadata.uid:
        return {"status": "Ingress identity conflict", "ready": False}
    if any(labels.get(k) != v for k, v in expected["metadata"]["labels"].items()):
        return {"status": "Ingress name conflict", "ready": False}
    if live.metadata.deletion_timestamp:
        return {"status": "Removing Ingress", "ready": False}
    if api.api_client.sanitize_for_serialization(live.spec) != expected["spec"]:
        return {"status": "Updating Ingress", "ready": False}
    if entry.get("pending_hostname"):
        return {"status": "Preparing replacement hostname", "ready": False}
    return {"status": "Ingress configured", "ready": True}


class KubernetesIngress:
    def __init__(self):
        self.api = client.NetworkingV1Api()

    def read(self, name, namespace):
        try:
            return self.api.read_namespaced_ingress(name, namespace, _request_timeout=5)
        except ApiException as exc:
            if exc.status != 404:
                raise
            return None

    def statuses(self, settings, record, platform, entries):
        api = self.api
        try:
            # A saved profile permits at most 64 ports.
            found = api.list_namespaced_ingress(
                settings.portal_namespace,
                label_selector=f"{LABEL}={record.id}",
                limit=65,
                _request_timeout=5,
            )
            by_name = {item.metadata.name: item for item in found.items}
        except (ApiException, HTTPError):
            return {
                key: {"status": "Ingress status unavailable", "ready": False}
                for key in entries
            }
        result = {}
        for key, entry in entries.items():
            expected = desired_route(record, platform, settings, entry)
            name = expected["metadata"]["name"]
            live = by_name.get(name)
            if live is None:
                # A same-name foreign object won't appear in the ownership-label list.
                try:
                    live = self.read(name, settings.portal_namespace)
                except API_ERRORS:
                    result[key] = {
                        "status": "Ingress status unavailable",
                        "ready": False,
                    }
                    continue
            result[key] = (
                compare_route(api, entry, live, expected)
                if live
                else {"status": "Waiting for Ingress", "ready": False}
            )
        return result

    def reconcile(
        self, settings, record, platform, entry, *, enabled, check_lease, bind_uid, activate_hostname=None
    ):
        """Apply the desired route and return whether its absence was confirmed."""
        api = self.api
        metadata = route_metadata(record, settings, entry)
        ns, name = metadata["namespace"], metadata["name"]
        want = desired_route(record, platform, settings, entry) if enabled else None
        live = self.read(name, ns)
        if live is None:
            if entry["object_uid"]:
                check_lease()
                bind_uid(entry["object_uid"], None)
            if enabled:
                check_lease()
                created = api.create_namespaced_ingress(ns, want, _request_timeout=5)
                bind_uid(None, created.metadata.uid)
            return not enabled
        meta = live.metadata
        if not all(
            (meta.labels or {}).get(k) == v for k, v in metadata["labels"].items()
        ):
            logging.getLogger(__name__).warning(
                "preview_ingress_name_conflict name=%s", name
            )
            return False
        if entry["object_uid"] and entry["object_uid"] != meta.uid:
            return False
        if entry["object_uid"] is None:
            check_lease()
            bind_uid(None, meta.uid)
        if meta.deletion_timestamp:
            return False
        # Release the old controller's Ingress before assigning a different class.
        observed = (
            api.api_client.sanitize_for_serialization(live.spec) if enabled else None
        )
        if (
            not enabled
            or observed.get("ingressClassName") != want["spec"]["ingressClassName"]
        ):
            check_lease()
            api.delete_namespaced_ingress(
                name,
                ns,
                body={
                    "preconditions": {
                        "uid": meta.uid,
                        "resourceVersion": meta.resource_version,
                    }
                },
                _request_timeout=5,
            )
        elif observed != want["spec"]:
            # Keep metadata from admission, operators and other controllers.
            live.spec = want["spec"]
            check_lease()
            api.replace_namespaced_ingress(name, ns, live, _request_timeout=5)
        elif entry.get("pending_hostname"):
            check_lease()
            activate_hostname()
        return False
