"""Render tests for priorityClassName and the PodDisruptionBudgets on every workload (#469)."""

import os
from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM", "helm")

# Turns on every optional workload so each pod template renders
ALL_ON = {
    "edge": {"enabled": True},
    "dependencyTrack": {"enabled": True},
    "imageBuilder": {"enabled": True},
}

# values key -> (PDB name suffix, component label)
BUDGETS = {
    "backend": ("backend", "backend"),
    "web": ("web", "web"),
    "edge": ("edge", "edge"),
    "postgres": ("postgres", "postgres"),
    "opensearch": ("opensearch", "opensearch"),
    "trivy": ("trivy", "trivy"),
    "scannerAdapter": ("scanner-adapter", "scanner-adapter"),
    "dependencyTrack": ("dtrack", "dependency-track"),
    "imageBuilder": ("buildkitd", "image-builder"),
}


def merge(base, extra):
    out = dict(base)
    for key, value in extra.items():
        out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def render(values=None, chart=CHART):
    result = subprocess.run(
        [HELM, "template", "ak", str(chart), "--set", "secrets.existingSecret=render-test", "-f", "-"],
        input=yaml.safe_dump(merge(ALL_ON, values or {})), capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def pods(docs):
    return {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for d in docs if d["kind"] in ("Deployment", "StatefulSet", "Job")
    }


def budgets(docs):
    return {d["metadata"]["name"].removeprefix("ak-artifact-keeper-"): d for d in docs if d["kind"] == "PodDisruptionBudget"}


def fleet_job(values):
    fleet = {"fleet": {"enabled": True, "instanceId": "prio-test", "externalDatabaseBootstrap": {"enabled": True}}}
    docs = render(merge(fleet, values))
    return next(d for d in docs if d["kind"] == "Job" and d["metadata"]["labels"]["app.kubernetes.io/component"] == "fleet-db-bootstrap")["spec"]["template"]["spec"]


class PriorityClassTests(unittest.TestCase):
    def test_default_renders_no_priority_class(self):
        specs = pods(render())
        self.assertGreaterEqual(len(specs), 10)
        for name, spec in specs.items():
            with self.subTest(pod=name):
                self.assertNotIn("priorityClassName", spec)

    def test_global_priority_class_reaches_every_pod(self):
        specs = pods(render({"global": {"priorityClassName": "ak-shared"}}))
        for name, spec in specs.items():
            with self.subTest(pod=name):
                self.assertEqual(spec.get("priorityClassName"), "ak-shared")
        self.assertEqual(fleet_job({"global": {"priorityClassName": "ak-shared"}}).get("priorityClassName"), "ak-shared")

    def test_component_value_overrides_global(self):
        values = {"global": {"priorityClassName": "ak-shared"}}
        for key in BUDGETS:
            values[key] = {"priorityClassName": f"ak-{key.lower()}"}
        docs = render(values)
        for d in docs:
            if d["kind"] not in ("Deployment", "StatefulSet", "Job"):
                continue
            component = d["metadata"]["labels"]["app.kubernetes.io/component"]
            key = next(k for k, (_, label) in BUDGETS.items() if label == component)
            with self.subTest(pod=d["metadata"]["name"]):
                self.assertEqual(d["spec"]["template"]["spec"]["priorityClassName"], f"ak-{key.lower()}")
        self.assertEqual(fleet_job({"backend": {"priorityClassName": "ak-backend"}})["priorityClassName"], "ak-backend")


class PodDisruptionBudgetTests(unittest.TestCase):
    def test_default_renders_no_budget(self):
        self.assertEqual(budgets(render()), {})

    def test_every_component_gets_a_budget_that_selects_its_pods(self):
        docs = render({key: {"podDisruptionBudget": {"enabled": True}} for key in BUDGETS})
        rendered = budgets(docs)
        self.assertEqual(set(rendered), {name for name, _ in BUDGETS.values()})
        workloads = [d for d in docs if d["kind"] in ("Deployment", "StatefulSet")]
        for key, (name, component) in BUDGETS.items():
            with self.subTest(component=key):
                pdb = rendered[name]
                self.assertEqual(pdb["metadata"]["labels"]["app.kubernetes.io/component"], component)
                self.assertEqual(pdb["spec"]["minAvailable"], 1)
                self.assertNotIn("maxUnavailable", pdb["spec"])
                selector = pdb["spec"]["selector"]["matchLabels"]
                matched = [w for w in workloads if selector.items() <= w["spec"]["template"]["metadata"]["labels"].items()]
                self.assertEqual([w["metadata"]["labels"]["app.kubernetes.io/component"] for w in matched], [component])

    def test_max_unavailable_wins_and_zero_is_kept(self):
        docs = render({
            "opensearch": {"replicaCount": 3, "podDisruptionBudget": {"enabled": True, "maxUnavailable": 1}},
            "trivy": {"podDisruptionBudget": {"enabled": True, "minAvailable": 0}},
            "postgres": {"podDisruptionBudget": {"enabled": True, "maxUnavailable": 0}},
            "web": {"podDisruptionBudget": {"enabled": True, "maxUnavailable": "50%"}},
        })
        rendered = budgets(docs)
        self.assertEqual(rendered["opensearch"]["spec"]["maxUnavailable"], 1)
        self.assertNotIn("minAvailable", rendered["opensearch"]["spec"])
        self.assertEqual(rendered["trivy"]["spec"]["minAvailable"], 0)
        self.assertEqual(rendered["postgres"]["spec"]["maxUnavailable"], 0)
        self.assertEqual(rendered["web"]["spec"]["maxUnavailable"], "50%")

    def test_disabled_component_renders_no_budget(self):
        values = {key: {"enabled": False, "podDisruptionBudget": {"enabled": True}} for key in BUDGETS}
        values["secrets"] = {"existingSecret": "render-test"}
        values["externalDatabase"] = {"host": "db.example.com", "username": "ak", "existingSecret": "render-test"}
        self.assertEqual(budgets(render(values)), {})

    def test_dependency_track_budget_leaves_out_its_init_job(self):
        docs = render({"dependencyTrack": {"podDisruptionBudget": {"enabled": True}}})
        selector = budgets(docs)["dtrack"]["spec"]["selector"]
        self.assertEqual(selector["matchExpressions"], [{"key": "job-name", "operator": "DoesNotExist"}])
        job = next(d for d in docs if d["kind"] == "Job" and d["metadata"]["name"].startswith("ak-artifact-keeper-dtrack-init"))
        self.assertLessEqual(selector["matchLabels"].items(), job["spec"]["template"]["metadata"]["labels"].items())


class ReuseValuesTests(unittest.TestCase):
    """helm upgrade --reuse-values keeps the previous chart's values, which lack the new keys"""

    def test_missing_keys_render_like_before(self):
        values = {"global": {"priorityClassName": None}}
        for key in BUDGETS:
            values[key] = {"priorityClassName": None, "podDisruptionBudget": None}
        docs = render(values)
        self.assertEqual(budgets(docs), {})
        for name, spec in pods(docs).items():
            with self.subTest(pod=name):
                self.assertNotIn("priorityClassName", spec)

    def test_budget_without_max_unavailable_key_uses_min_available(self):
        for cleared in (None, ""):
            docs = render({key: {"podDisruptionBudget": {"enabled": True, "maxUnavailable": cleared}} for key in BUDGETS})
            for name, pdb in budgets(docs).items():
                with self.subTest(budget=name, maxUnavailable=cleared):
                    self.assertEqual(pdb["spec"]["minAvailable"], 1)
                    self.assertNotIn("maxUnavailable", pdb["spec"])


if __name__ == "__main__":
    unittest.main()
