"""Render tests for scannerAdapter.environmentSecrets (#476)."""

from pathlib import Path
import os
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]


def render(values):
    result = subprocess.run(
        [os.environ.get("HELM", "helm"), "template", "ak", str(CHART), "--namespace", "test",
         "--set", "secrets.existingSecret=render-test", "-f", "-"],
        input=yaml.safe_dump(values), capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def adapter_env(docs):
    deploy = next(d for d in docs if d["kind"] == "Deployment"
                  and d["metadata"]["name"].endswith("-scanner-adapter"))
    container = next(c for c in deploy["spec"]["template"]["spec"]["containers"]
                     if c["name"] == "scanner-adapter")
    return container["env"]


class ScannerAdapterEnvironmentSecretsTests(unittest.TestCase):
    def test_renders_secret_key_ref_and_optional(self):
        docs = render({
            "scannerAdapter": {
                "enabled": True,
                "environmentSecrets": [
                    {
                        "name": "SCANNER_ADAPTER_TOKEN",
                        "secretKeyRef": {"name": "ak-scanner", "key": "vulndb-token"},
                    },
                    {
                        "name": "TRIVY_TOKEN",
                        "secretKeyRef": {
                            "name": "ak-trivy",
                            "key": "token",
                            "optional": True,
                        },
                    },
                ],
            }
        })
        env = adapter_env(docs)
        by_name = {e["name"]: e for e in env}
        self.assertEqual(by_name["SCANNER_ADAPTER_TOKEN"], {
            "name": "SCANNER_ADAPTER_TOKEN",
            "valueFrom": {
                "secretKeyRef": {"name": "ak-scanner", "key": "vulndb-token"},
            },
        })
        self.assertEqual(by_name["TRIVY_TOKEN"], {
            "name": "TRIVY_TOKEN",
            "valueFrom": {
                "secretKeyRef": {
                    "name": "ak-trivy",
                    "key": "token",
                    "optional": True,
                },
            },
        })

    def test_environment_secret_overrides_plain_env(self):
        docs = render({
            "scannerAdapter": {
                "enabled": True,
                "env": {"SCANNER_ADAPTER_TOKEN": "plaintext-ignored"},
                "environmentSecrets": [
                    {
                        "name": "SCANNER_ADAPTER_TOKEN",
                        "secretKeyRef": {"name": "ak-scanner", "key": "vulndb-token"},
                    }
                ],
            }
        })
        matches = [e for e in adapter_env(docs) if e["name"] == "SCANNER_ADAPTER_TOKEN"]
        self.assertEqual(len(matches), 1)
        self.assertIn("valueFrom", matches[0])
        self.assertNotIn("value", matches[0])


if __name__ == "__main__":
    unittest.main()
