"""Offline Helm render tests for the opt-in scan-worker Deployment."""

import collections
import os
from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM", "helm")


def helm(values, *args):
    values = {"secrets": {"existingSecret": "scan-worker-render-test"}, **values}
    return subprocess.run(
        [HELM, "template", "ak", str(CHART), "-f", "-", *args],
        input=yaml.safe_dump(values), capture_output=True, text=True,
    )


def render_all(values, *args):
    result = helm(values, *args)
    if result.returncode:
        raise AssertionError(result.stderr)
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def named(docs, kind, suffix):
    found = [d for d in docs if d["kind"] == kind and d["metadata"]["name"].endswith(suffix)]
    return found[0] if found else None


def render(values):
    docs = render_all(values)
    return {
        doc["metadata"]["labels"].get("app.kubernetes.io/component"): doc
        for doc in docs if doc["kind"] == "Deployment"
    }


def container(deployment):
    return deployment["spec"]["template"]["spec"]["containers"][0]


def env(deployment):
    return {e["name"]: e.get("value") for e in container(deployment)["env"]}


def env_names(deployment):
    return [e["name"] for e in container(deployment)["env"]]


ON_S3 = {
    "scanWorker": {"enabled": True},
    "backend": {"env": {"STORAGE_BACKEND": "s3"}},
    "dependencyTrack": {"existingApiKeySecret": "dtrack-api-key"},
}


def pod(deployment):
    return deployment["spec"]["template"]["spec"]


def volumes(deployment):
    return {v["name"]: v for v in pod(deployment)["volumes"]}


def mounts(deployment):
    return {m["mountPath"]: m for m in container(deployment)["volumeMounts"]}


def with_values(base, **sections):
    merged = {key: dict(value) if isinstance(value, dict) else value for key, value in base.items()}
    for key, value in sections.items():
        merged[key] = {**merged.get(key, {}), **value}
    return merged


RWX = {"persistence": {"enabled": True, "accessModes": ["ReadWriteMany"]}}


class ScanWorkerTests(unittest.TestCase):
    def test_disabled_by_default_and_backend_has_no_scan_env(self):
        deployments = render({})
        self.assertNotIn("scan-worker", deployments)
        names = env_names(deployments["backend"])
        self.assertNotIn("SCAN_QUEUE_ENABLED", names)
        self.assertNotIn("SCAN_WORKER_ENABLED", names)

    def test_enabled_splits_api_pods_from_the_worker(self):
        deployments = render(ON_S3)
        backend, worker = env(deployments["backend"]), env(deployments["scan-worker"])
        self.assertEqual(backend["SCAN_QUEUE_ENABLED"], "true")
        self.assertEqual(backend["SCAN_WORKER_ENABLED"], "false")
        self.assertEqual(worker["SCAN_QUEUE_ENABLED"], "true")
        self.assertEqual(worker["SCAN_WORKER_ENABLED"], "true")
        self.assertEqual(worker["SCAN_WORKER_CONCURRENCY"], "8")

    def test_worker_shares_the_backend_env(self):
        deployments = render(ON_S3)
        backend, worker = env(deployments["backend"]), env(deployments["scan-worker"])
        for name in ("STORAGE_BACKEND", "DATABASE_URL"):
            self.assertIn(name, worker)
        self.assertEqual(worker["STORAGE_BACKEND"], backend["STORAGE_BACKEND"])

    def test_refuses_storage_the_worker_cannot_read(self):
        result = helm({"scanWorker": {"enabled": True}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("scanWorker.enabled needs the worker pods", result.stderr)

    def test_worker_env_overrides_backend_env_without_duplicates(self):
        deployments = render({
            "scanWorker": {"enabled": True, "env": {
                "MAX_CONCURRENT_SCAN_EXTRACTIONS": "16",
                "DATABASE_MAX_CONNECTIONS": "40",
            }},
            "backend": {"env": {
                "STORAGE_BACKEND": "s3",
                "MAX_CONCURRENT_SCAN_EXTRACTIONS": "4",
                "DATABASE_MAX_CONNECTIONS": "300",
                "SCAN_QUEUE_ENABLED": "true",
            }},
            "dependencyTrack": {"existingApiKeySecret": "dtrack-api-key"},
        })
        for component in ("backend", "scan-worker"):
            with self.subTest(component=component):
                counts = collections.Counter(env_names(deployments[component]))
                self.assertEqual([n for n, c in counts.items() if c > 1], [])
        backend, worker = env(deployments["backend"]), env(deployments["scan-worker"])
        self.assertEqual(backend["MAX_CONCURRENT_SCAN_EXTRACTIONS"], "4")
        self.assertEqual(backend["DATABASE_MAX_CONNECTIONS"], "300")
        self.assertEqual(worker["MAX_CONCURRENT_SCAN_EXTRACTIONS"], "16")
        self.assertEqual(worker["DATABASE_MAX_CONNECTIONS"], "40")

    def test_the_pod_that_scans_runs_the_scanner_variant(self):
        tagged = {"backend": {"image": {"tag": "1.14.0"}}}
        image = "ghcr.io/artifact-keeper/artifact-keeper-backend:1.14.0"
        self.assertEqual(container(render(tagged)["backend"])["image"], image + "-scanner")
        deployments = render({**ON_S3, "backend": {**ON_S3["backend"], **tagged["backend"]}})
        self.assertEqual(container(deployments["backend"])["image"], image)
        self.assertEqual(container(deployments["scan-worker"])["image"], image + "-scanner")

    def test_tags_that_bundle_grype_stay_as_they_are(self):
        for tag in ("1.12.4", "1.13.1", "1.12.4@sha256:abc", "1.14.0-alpine", "1.14.0-scanner"):
            with self.subTest(tag=tag):
                backend = render({"backend": {"image": {"tag": tag}}})["backend"]
                self.assertTrue(container(backend)["image"].endswith(":" + tag))

    def test_suffix_only_where_the_variant_is_published(self):
        cases = {
            "1.14": "1.14-scanner", "1.14-dev": "1.14-dev-scanner", "dev": "dev-scanner",
            "1.14.0-rc.1": "1.14.0-rc.1-scanner",
            # these predate the split or have no published -scanner tag
            "1.13": "1.13", "1.12": "1.12", "1.13-dev": "1.13-dev",
            "latest": "latest", "sha-0123abc": "sha-0123abc", "latest@sha256:abc": "latest@sha256:abc",
        }
        for tag, expected in cases.items():
            with self.subTest(tag=tag):
                backend = render({"backend": {"image": {"tag": tag}}})["backend"]
                self.assertEqual(container(backend)["image"], "ghcr.io/artifact-keeper/artifact-keeper-backend:" + expected)

    def test_a_digest_pinned_dev_tag_takes_the_scanner_tag(self):
        # what Argo CD Image Updater writes for the dev and staging applications
        result = helm({"backend": {"image": {"tag": "dev@sha256:" + "a" * 64}}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("set backend.image.scannerTag", result.stderr)
        pinned = "dev-scanner@sha256:" + "b" * 64
        backend = render({"backend": {"image": {"tag": "dev@sha256:" + "a" * 64, "scannerTag": pinned}}})["backend"]
        self.assertTrue(container(backend)["image"].endswith(":" + pinned))

    def test_argocd_digest_applications_track_the_scanner_image(self):
        for name in ("applicationset.yaml", "mesh-test-applicationset.yaml"):
            with self.subTest(name=name):
                text = (CHART.parents[1] / "argocd" / name).read_text()
                self.assertRegex(text, r"backendscanner=ghcr\.io/artifact-keeper/artifact-keeper-backend:[^,']*-scanner")
                self.assertIn("argocd-image-updater.argoproj.io/backendscanner.helm.image-tag: backend.image.scannerTag", text)

    def test_cosign_verifies_the_scanner_variant_on_the_worker(self):
        values = {**ON_S3, "backend": {**ON_S3["backend"], "image": {"tag": "1.14.0"}}, "cosign": {"enabled": True}}
        deployments = render(values)
        for component, suffix in (("scan-worker", "1.14.0-scanner"), ("backend", "1.14.0")):
            with self.subTest(component=component):
                (verify,) = pod(deployments[component])["initContainers"][:1]
                self.assertEqual(verify["command"][-1], container(deployments[component])["image"])
                self.assertTrue(verify["command"][-1].endswith(":" + suffix))

    def test_a_digest_pinned_tag_needs_the_scanner_tag(self):
        result = helm({"backend": {"image": {"tag": "1.14.0@sha256:abc"}}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("set backend.image.scannerTag", result.stderr)
        pinned = "1.14.0-scanner@sha256:def"
        backend = render({"backend": {"image": {"tag": "1.14.0@sha256:abc", "scannerTag": pinned}}})["backend"]
        self.assertTrue(container(backend)["image"].endswith(":" + pinned))

    def test_liveness_tolerates_a_busy_worker(self):
        probe = container(render(ON_S3)["scan-worker"])["livenessProbe"]
        self.assertGreaterEqual(probe["timeoutSeconds"], 5)
        # /healthz answers 503 while a dependency is down, /livez checks none
        self.assertEqual(probe["httpGet"]["path"], "/livez")
        self.assertGreaterEqual(probe["failureThreshold"], 5)

    def test_worker_env_replaces_chart_and_secret_env_without_duplicates(self):
        values = with_values(
            ON_S3,
            scanWorker={"enabled": True, "env": {"TRIVY_ADAPTER_URL": "http://adapter:8090", "OIDC_CLIENT_SECRET_FILE": "/x"}},
            backend={"env": {"STORAGE_BACKEND": "s3"}, "environmentSecrets": [
                {"name": "OIDC_CLIENT_SECRET_FILE", "secretKeyRef": {"name": "oidc", "key": "path"}},
            ]},
        )
        worker = render(values)["scan-worker"]
        counts = collections.Counter(env_names(worker))
        self.assertEqual([n for n, c in counts.items() if c > 1], [])
        self.assertEqual(env(worker)["TRIVY_ADAPTER_URL"], "http://adapter:8090")
        self.assertEqual(env(worker)["OIDC_CLIENT_SECRET_FILE"], "/x")

    def test_refuses_scan_flags_in_worker_env(self):
        for name in ("SCAN_QUEUE_ENABLED", "SCAN_WORKER_ENABLED", "SCAN_WORKER_CONCURRENCY"):
            with self.subTest(name=name):
                result = helm(with_values(ON_S3, scanWorker={"env": {name: "4"}}))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"scanWorker.env sets {name}", result.stderr)

    def test_refuses_credentials_in_worker_env(self):
        result = helm(with_values(ON_S3, scanWorker={"env": {"S3_SECRET_ACCESS_KEY": "x"}}))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("scanWorker.env sets S3_SECRET_ACCESS_KEY", result.stderr)
        allowed = with_values(ON_S3, scanWorker={"env": {"S3_SECRET_ACCESS_KEY": "x"}}, backend={"allowCredentialsInEnv": True})
        self.assertIn("scan-worker", render(allowed))

    def test_reuse_values_without_scan_worker_block(self):
        values = {"scanWorker": None, "serviceMonitor": {"enabled": True}, "backend": {"metricsListener": {"enabled": True}}}
        for args in ((), ("--is-upgrade",)):
            with self.subTest(args=args):
                docs = render_all(values, *args)
                self.assertIsNone(named(docs, "Deployment", "-scan-worker"))
                self.assertIsNone(named(docs, "NetworkPolicy", "-scan-worker"))

    def test_network_policy_selects_the_worker(self):
        values = with_values(ON_S3, backend={"env": {"STORAGE_BACKEND": "s3"}, "metricsListener": {"enabled": True, "port": 9091}})
        policy = named(render_all(values), "NetworkPolicy", "-scan-worker")
        self.assertEqual(policy["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"], "scan-worker")
        self.assertEqual(policy["spec"]["policyTypes"], ["Ingress", "Egress"])
        (rule,) = policy["spec"]["ingress"]
        self.assertEqual(rule["ports"], [{"port": 9091, "protocol": "TCP"}])
        egress_ports = {p["port"] for r in policy["spec"]["egress"] for p in r["ports"]}
        self.assertTrue({53, 5432, 8090, 443} <= egress_ports)
        closed = named(render_all(ON_S3), "NetworkPolicy", "-scan-worker")
        self.assertEqual(closed["spec"]["ingress"], [])

    def test_cosign_verifies_the_worker_image(self):
        worker = render(with_values(ON_S3, cosign={"enabled": True}))["scan-worker"]
        (verify,) = pod(worker)["initContainers"]
        self.assertEqual(verify["name"], "verify-image-signature")
        self.assertEqual(verify["command"][-1], container(worker)["image"])

    def test_worker_image_follows_the_image_helper(self):
        digest = "ghcr.io/artifact-keeper/artifact-keeper-backend@sha256:" + "a" * 64
        cases = [
            ({"global": {"imageRegistry": "mirror.example.com"}}, "mirror.example.com/artifact-keeper/artifact-keeper-backend:"),
            ({"backend": {"env": {"STORAGE_BACKEND": "s3"}, "image": {"repository": digest}}}, digest),
        ]
        for extra, expected in cases:
            with self.subTest(expected=expected):
                deployments = render(with_values(ON_S3, **extra))
                self.assertTrue(container(deployments["scan-worker"])["image"].startswith(expected))
                self.assertEqual(container(deployments["scan-worker"])["image"], container(deployments["backend"])["image"])

    def test_existing_claim_is_mounted(self):
        for worker in ({"enabled": True}, {"enabled": True, "colocateWithBackend": True}):
            with self.subTest(worker=worker):
                persistence = {"enabled": True, "existingClaim": "artifacts", "accessModes": ["ReadWriteMany"]}
                values = {"scanWorker": worker, "backend": {"persistence": persistence}, "dependencyTrack": {"existingApiKeySecret": "k"}}
                claim = volumes(render(values)["scan-worker"])["storage"]["persistentVolumeClaim"]["claimName"]
                self.assertEqual(claim, "artifacts")

    def test_read_write_many_and_colocated_mount_storage(self):
        rwx = {"scanWorker": {"enabled": True}, "backend": RWX, "dependencyTrack": {"existingApiKeySecret": "k"}}
        colocated = {"scanWorker": {"enabled": True, "colocateWithBackend": True}, "dependencyTrack": {"existingApiKeySecret": "k"}}
        for values in (rwx, colocated):
            with self.subTest(values=values):
                worker = render(values)["scan-worker"]
                self.assertEqual(mounts(worker)["/data/storage"]["subPath"], "storage")
                self.assertEqual(volumes(worker)["storage"]["persistentVolumeClaim"]["claimName"], "ak-artifact-keeper-storage")
        affinity = pod(render(colocated)["scan-worker"])["affinity"]["podAffinity"]
        self.assertIn("requiredDuringSchedulingIgnoredDuringExecution", affinity)

    def test_storage_fail_cases(self):
        cases = [
            ({"scanWorker": {"enabled": True, "colocateWithBackend": True}, "backend": {"persistence": {"enabled": True, "accessModes": ["ReadWriteOncePod"]}}}, "cannot share a ReadWriteOncePod volume"),
            ({"scanWorker": {"enabled": True, "colocateWithBackend": True, "affinity": {"podAffinity": {}}}}, "colocateWithBackend and scanWorker.affinity both set"),
            ({"scanWorker": {"enabled": True, "colocateWithBackend": True}, "backend": {"persistence": {"enabled": False}}}, "backend.persistence.enabled is false"),
        ]
        for values, message in cases:
            with self.subTest(message=message):
                result = helm({**values, "dependencyTrack": {"existingApiKeySecret": "k"}})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_dependency_track_key_file_reaches_the_worker(self):
        base = {"scanWorker": {"enabled": True}, "backend": {"env": {"STORAGE_BACKEND": "s3"}}}
        result = helm(base)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dependencyTrack.existingApiKeySecret", result.stderr)
        shared = with_values(base, backend={"env": {"STORAGE_BACKEND": "s3"}, "sharedConfig": {"accessModes": ["ReadWriteMany"]}})
        worker = render(shared)["scan-worker"]
        self.assertEqual(env(worker)["DEPENDENCY_TRACK_API_KEY_FILE"], "/shared/dtrack-api-key")
        self.assertTrue(mounts(worker)["/shared"]["readOnly"])
        self.assertEqual(volumes(worker)["shared-config"]["persistentVolumeClaim"]["claimName"], "ak-artifact-keeper-shared-config")
        colocated = {"scanWorker": {"enabled": True, "colocateWithBackend": True}}
        self.assertIn("/shared", mounts(render(colocated)["scan-worker"]))
        keyed = render(ON_S3)["scan-worker"]
        self.assertNotIn("/shared", mounts(keyed))
        self.assertNotIn("DEPENDENCY_TRACK_API_KEY_FILE", env(keyed))

    def test_refused_in_fleet_mode(self):
        values = with_values(
            ON_S3,
            fleet={"enabled": True, "instanceId": "worker-test", "externalDatabaseBootstrap": {
                "host": "postgres.example.com", "adminSecret": "db-admin", "existingSecret": "db-instance",
            }},
            postgres={"enabled": False},
        )
        result = helm(values)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not supported in fleet mode", result.stderr)

    def test_service_monitor_carries_the_labels(self):
        values = with_values(
            ON_S3,
            backend={"env": {"STORAGE_BACKEND": "s3"}, "metricsListener": {"enabled": True}},
            serviceMonitor={"enabled": True, "labels": {"release": "kube-prom-stack"}},
        )
        monitor = named(render_all(values), "ServiceMonitor", "-scan-worker")
        self.assertEqual(monitor["metadata"]["labels"]["release"], "kube-prom-stack")

    def test_pod_labels_and_annotations(self):
        inherited = with_values(ON_S3, backend={"env": {"STORAGE_BACKEND": "s3"}, "podLabels": {"mesh": "on"}, "podAnnotations": {"inject": "yes"}})
        meta = render(inherited)["scan-worker"]["spec"]["template"]["metadata"]
        self.assertEqual(meta["labels"]["mesh"], "on")
        self.assertEqual(meta["annotations"], {"inject": "yes"})
        own = with_values(inherited, scanWorker={"enabled": True, "podLabels": {"mesh": "off"}, "podAnnotations": {"inject": "no"}})
        meta = render(own)["scan-worker"]["spec"]["template"]["metadata"]
        self.assertEqual(meta["labels"]["mesh"], "off")
        self.assertEqual(meta["annotations"], {"inject": "no"})

    def test_openshift_overlay_clears_the_worker_uid(self):
        result = subprocess.run(
            [HELM, "template", "ak", str(CHART), "-f", str(CHART / "values-openshift.yaml"), "-f", "-"],
            input=yaml.safe_dump({**ON_S3, "secrets": {"existingSecret": "x"}, "route": {"host": "ak.apps.example.com"}}),
            capture_output=True, text=True,
        )
        if result.returncode:
            raise AssertionError(result.stderr)
        docs = [d for d in yaml.safe_load_all(result.stdout) if d]
        context = pod(named(docs, "Deployment", "-scan-worker"))["securityContext"]
        self.assertNotIn("runAsUser", context)
        self.assertNotIn("fsGroup", context)
        self.assertTrue(context["runAsNonRoot"])

    def test_worker_requests_ephemeral_storage(self):
        resources = container(render(ON_S3)["scan-worker"])["resources"]
        self.assertIn("ephemeral-storage", resources["requests"])
        self.assertIn("ephemeral-storage", resources["limits"])


if __name__ == "__main__":
    unittest.main()
