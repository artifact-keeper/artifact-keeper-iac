"""Render tests for the idle keep-alive defaults behind an ingress (#472)."""

import os
from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM", "helm")
HEADER_READ = "HTTP_HEADER_READ_TIMEOUT_SECS"


def render(values, *args):
    values = {"secrets": {"existingSecret": "keep-alive-render-test"}, **values}
    result = subprocess.run(
        [HELM, "template", "ak", str(CHART), "-f", "-", *args],
        input=yaml.safe_dump(values), capture_output=True, text=True,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return list(yaml.safe_load_all(result.stdout))


def container_env(docs, component):
    """Return [(name, value)] for the main container of a component."""
    deployment = next(
        d for d in docs
        if d and d["kind"] == "Deployment"
        and d["metadata"]["labels"].get("app.kubernetes.io/component") == component
    )
    container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == component)
    return [(e["name"], e.get("value", e.get("valueFrom"))) for e in container["env"]]


def backend_env(values, *args):
    return container_env(render(values, *args), "backend")


def backend_grace(values):
    deployment = next(
        d for d in render(values)
        if d and d["kind"] == "Deployment"
        and d["metadata"]["labels"].get("app.kubernetes.io/component") == "backend"
    )
    return deployment["spec"]["template"]["spec"].get("terminationGracePeriodSeconds")


def web_env(values, *args):
    return container_env(render(values, *args), "web")


class BackendIdleTimeoutTests(unittest.TestCase):
    def test_ingress_raises_the_idle_timeout_above_ingress_nginx(self):
        self.assertIn((HEADER_READ, "75"), backend_env({}))

    def test_no_ingress_keeps_the_backend_default(self):
        env = dict(backend_env({"ingress": {"enabled": False}}))
        self.assertNotIn(HEADER_READ, env)

    def test_backend_env_wins(self):
        env = backend_env({"backend": {"env": {HEADER_READ: "120"}}})
        self.assertEqual([v for n, v in env if n == HEADER_READ], ["120"])

    def test_environment_secret_wins(self):
        values = {"backend": {"environmentSecrets": [{"name": HEADER_READ, "secretKeyRef": {"name": "s", "key": "k"}}]}}
        env = backend_env(values)
        self.assertEqual(len([n for n, _ in env if n == HEADER_READ]), 1)
        self.assertNotIn((HEADER_READ, "75"), env)


class BackendGracePeriodTests(unittest.TestCase):
    def test_grace_period_covers_the_header_read_wait(self):
        self.assertEqual(backend_grace({}), 80)

    def test_grace_period_adds_the_drain(self):
        self.assertEqual(backend_grace({"backend": {"env": {"SHUTDOWN_DRAIN_SECS": "10"}}}), 90)

    def test_backend_shutdown_values_own_the_grace_period(self):
        # backend.shutdown (iac #458) derives its own grace period, this one stays out of its way
        self.assertNotEqual(backend_grace({"backend": {"shutdown": {"terminationGracePeriodSeconds": 120}}}), 80)

    def test_no_grace_period_without_the_chart_default(self):
        for values in ({"ingress": {"enabled": False}}, {"backend": {"env": {HEADER_READ: "10"}}}):
            with self.subTest(values=values):
                self.assertIsNone(backend_grace(values))


class WebEnvTests(unittest.TestCase):
    def test_extra_web_env_keys_render(self):
        env = dict(web_env({"web": {"env": {"KEEP_ALIVE_TIMEOUT": 65000}}}))
        self.assertEqual(env["KEEP_ALIVE_TIMEOUT"], "65000")

    def test_chart_owned_names_render_once(self):
        values = {"web": {
            "enforceHttps": True,
            "proxy": {"enabled": True, "httpProxy": "http://proxy:3128"},
            "env": {
                "BACKEND_URL": "http://elsewhere", "AK_ENFORCE_HTTPS": "false",
                "HTTP_PROXY": "http://other", "NO_PROXY": "x",
                "NODE_ENV": "production", "NEXT_PUBLIC_API_URL": "",
            },
        }}
        env = web_env(values)
        names = [n for n, _ in env]
        self.assertEqual(len(names), len(set(names)), names)
        self.assertNotEqual(dict(env)["BACKEND_URL"], "http://elsewhere")
        self.assertEqual(dict(env)["AK_ENFORCE_HTTPS"], "true")
        self.assertEqual(dict(env)["HTTP_PROXY"], "http://proxy:3128")

    def test_non_scalar_web_env_fails(self):
        values = {"secrets": {"existingSecret": "keep-alive-render-test"}, "web": {"env": {"X": {"a": 1}}}}
        result = subprocess.run(
            [HELM, "template", "ak", str(CHART), "-f", "-"],
            input=yaml.safe_dump(values), capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("web.env.X must be a string, number or boolean", result.stderr)

    def test_no_web_keep_alive_by_default(self):
        self.assertNotIn("KEEP_ALIVE_TIMEOUT", dict(web_env({})))


if __name__ == "__main__":
    unittest.main()
