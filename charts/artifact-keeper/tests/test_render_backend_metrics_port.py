"""Offline render tests for the metrics listener port guard (#450)."""

import os
from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM", "helm")
BASE = ["--set", "secrets.existingSecret=render-test"]


def render(values):
    """Render the chart and return the completed process."""
    return subprocess.run(
        [HELM, "template", "ak", str(CHART), *BASE, "-f", "-"],
        input=yaml.safe_dump(values), capture_output=True, text=True, check=False,
    )


def listener(port, enabled=True, **service):
    values = {"backend": {"metricsListener": {"enabled": enabled, "port": port}}}
    if service:
        values["backend"]["service"] = service
    return values


class MetricsPortTests(unittest.TestCase):
    def test_default_port_renders(self):
        result = render(listener(9091))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_grpc_port_is_refused(self):
        result = render(listener(9090))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with backend.service.grpcPort (9090)", result.stderr)

    def test_http_port_is_refused(self):
        result = render(listener(8080))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with backend.service.httpPort (8080)", result.stderr)

    def test_custom_service_ports_are_checked(self):
        result = render(listener(9091, grpcPort=9091))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with backend.service.grpcPort (9091)", result.stderr)

    def test_disabled_listener_is_not_checked(self):
        result = render(listener(9090, enabled=False))
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
