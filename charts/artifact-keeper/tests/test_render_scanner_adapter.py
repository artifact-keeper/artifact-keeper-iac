"""Offline render tests for the scanner adapter and its backend client."""

import os
from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]


def render(adapter, backend=None):
    values = {"scannerAdapter": adapter, "backend": backend or {},
              "secrets": {"existingSecret": "test-core"}}
    p = subprocess.run(
        [os.environ.get("HELM", "helm"), "template", "demo", str(CHART),
         "--namespace", "team", "-f", "-"],
        input=yaml.safe_dump(values), text=True, capture_output=True,
    )
    if p.returncode:
        raise ValueError(p.stderr)
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(p.stdout)
            if d and d["kind"] in ("Secret", "Deployment")}


def pod(docs, component):
    return docs["demo-artifact-keeper-" + component]["spec"]["template"]["spec"]


def env(spec):
    entries = spec["containers"][0]["env"]
    return {e["name"]: e.get("value") for e in entries}


class ScannerSettings(unittest.TestCase):
    def test_defaults(self):
        docs = render({})
        backend = env(pod(docs, "backend"))
        adapter = env(pod(docs, "scanner-adapter"))
        self.assertNotIn("TRIVY_ADAPTER_TOKEN_FILE", backend)
        self.assertNotIn("SCANNER_SCAN_TOKENS_FILE", adapter)
        self.assertNotIn("TRIVY_ADAPTER_REGISTRY_URL", backend)
        self.assertNotIn("SCANNER_ADAPTER_READY_TIMEOUT_SECS", backend)
        self.assertNotIn("SCANNER_TRIVY_CACHE_PARTITION_MODE", adapter)
        self.assertNotIn("demo-artifact-keeper-scan-token", docs)

    def check_mounts(self, docs, name, key):
        for component, variable in (("backend", "TRIVY_ADAPTER_TOKEN_FILE"),
                                    ("scanner-adapter", "SCANNER_SCAN_TOKENS_FILE")):
            spec = pod(docs, component)
            mount = next(m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "scan-token")
            self.assertTrue(mount["readOnly"])
            self.assertNotIn("subPath", mount)
            self.assertEqual(env(spec)[variable], mount["mountPath"] + "/token")
            vol = next(v for v in spec["volumes"] if v["name"] == "scan-token")
            self.assertEqual(vol["secret"]["secretName"], name)
            self.assertEqual(vol["secret"]["items"], [{"key": key, "path": "token"}])

    def test_existing_secret(self):
        docs = render({"scanToken": {"existingSecret": "shared", "key": "scan"}})
        self.check_mounts(docs, "shared", "scan")
        self.assertNotIn("demo-artifact-keeper-scan-token", docs)

    def test_generated_secret(self):
        docs = render({"scanToken": {"generate": True}})
        name = "demo-artifact-keeper-scan-token"
        self.check_mounts(docs, name, "token")
        self.assertTrue(docs[name]["data"]["token"])

    def test_registry_and_readiness(self):
        docs = render({"cachePartitionMode": "registry", "readyTimeoutSeconds": 60},
                      {"service": {"httpPort": 8088}})
        backend = env(pod(docs, "backend"))
        self.assertEqual(backend["TRIVY_ADAPTER_REGISTRY_URL"],
                         "http://demo-artifact-keeper-backend.team.svc:8088")
        self.assertEqual(backend["SCANNER_ADAPTER_READY_TIMEOUT_SECS"], "60")
        self.assertEqual(env(pod(docs, "scanner-adapter"))["SCANNER_TRIVY_CACHE_PARTITION_MODE"], "registry")

    def test_env_overrides_once(self):
        custom = {"TRIVY_ADAPTER_REGISTRY_URL": "https://registry.example.org",
                  "SCANNER_ADAPTER_READY_TIMEOUT_SECS": "25"}
        docs = render({"env": {"SCANNER_TRIVY_CACHE_PARTITION_MODE": "registry"},
                       "readyTimeoutSeconds": 60}, {"env": custom})
        backend = pod(docs, "backend")
        for key, value in custom.items():
            self.assertEqual([e["value"] for e in backend["containers"][0]["env"]
                              if e["name"] == key], [value])

    def test_disabled(self):
        docs = render({"enabled": False, "scanToken": {"generate": True},
                       "readyTimeoutSeconds": 30, "cachePartitionMode": "registry"})
        self.assertNotIn("demo-artifact-keeper-scan-token", docs)
        self.assertNotIn("TRIVY_ADAPTER_TOKEN_FILE", env(pod(docs, "backend")))
        self.assertNotIn("scan-token", [v["name"] for v in pod(docs, "backend")["volumes"]])

    def test_invalid_settings(self):
        for settings in ({"readyTimeoutSeconds": 0}, {"readyTimeoutSeconds": 3601},
                         {"cachePartitionMode": "unknown"},
                         {"scanToken": {"generate": True, "existingSecret": "shared"}},
                         {"scanToken": {"existingSecret": "shared", "key": ""}},
                         {"scanToken": {"generate": True}, "env": {"SCANNER_SCAN_TOKENS_FILE": "/other"}}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                render(settings)
        with self.assertRaisesRegex(ValueError, "TRIVY_ADAPTER_TOKEN"):
            render({"scanToken": {"generate": True}}, {"env": {"TRIVY_ADAPTER_TOKEN_FILE": "/other"}})
