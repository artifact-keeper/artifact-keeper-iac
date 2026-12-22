"""Offline Helm render tests for backend.migrationJob (artifact-keeper#6194)."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM", "helm")


def render(values, *args):
    values = {"secrets": {"existingSecret": "migrate-render-test"}, **values}
    result = subprocess.run(
        [HELM, "template", "ak", str(CHART), "-f", "-", *args],
        input=yaml.safe_dump(values), capture_output=True, text=True,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def jobs(docs):
    return [d for d in docs if d["kind"] == "Job" and d["metadata"]["name"].endswith("-backend-migrate")]


def backend_env(docs):
    deployment = next(
        d for d in docs
        if d["kind"] == "Deployment"
        and d["metadata"]["labels"].get("app.kubernetes.io/component") == "backend"
    )
    container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "backend")
    return container["env"]


def env_names(env):
    return [e["name"] for e in env]


# db-migrate ships in backend 1.13.0 (artifact-keeper#6298)
NEW = {"tag": "1.13.0"}
ENABLED = {"backend": {"migrationJob": {"enabled": True}, "image": NEW}}


def render_error(values, *args):
    values = {"secrets": {"existingSecret": "migrate-render-test"}, **values}
    return subprocess.run(
        [HELM, "template", "ak", str(CHART), "-f", "-", *args],
        input=yaml.safe_dump(values), capture_output=True, text=True,
    )


def render_reused(values, *args):
    """`helm upgrade --reuse-values` from a chart before backend.migrationJob:
    the previous chart's defaults have no such block, so a --set only adds the
    keys it names."""
    with tempfile.TemporaryDirectory() as directory:
        chart = Path(directory) / "chart"
        shutil.copytree(CHART, chart, ignore=shutil.ignore_patterns("tests"))
        defaults = yaml.safe_load((chart / "values.yaml").read_text())
        del defaults["backend"]["migrationJob"]
        (chart / "values.yaml").write_text(yaml.safe_dump(defaults))
        values = {"secrets": {"existingSecret": "migrate-render-test"}, **values}
        result = subprocess.run(
            [HELM, "template", "ak", str(chart), "-f", "-", *args],
            input=yaml.safe_dump(values), capture_output=True, text=True,
        )
    if result.returncode:
        raise AssertionError(result.stderr)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def pod(job):
    return job["spec"]["template"]["spec"]


class ReuseValuesTests(unittest.TestCase):
    def test_missing_block_renders_without_job(self):
        for args in ((), ("--is-upgrade",)):
            with self.subTest(args=args):
                docs = render({"backend": {"migrationJob": None}}, *args)
                self.assertEqual(jobs(docs), [])
                self.assertNotIn("SKIP_MIGRATIONS", env_names(backend_env(docs)))
                self.assertEqual(jobs(render_reused({}, *args)), [])

    def test_enabling_on_reused_values_keeps_the_defaults(self):
        docs = render_reused(ENABLED, "--is-upgrade")
        (job,) = jobs(docs)
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 3600)
        self.assertEqual(job["spec"]["backoffLimit"], 1)
        self.assertEqual(pod(job)["containers"][0]["resources"]["limits"]["memory"], "256Mi")
        self.assertIn({"name": "SKIP_MIGRATIONS", "value": "true"}, backend_env(docs))

    def test_explicit_zero_backoff_is_kept(self):
        values = {"backend": {"migrationJob": {"enabled": True, "backoffLimit": 0}, "image": NEW}}
        (job,) = jobs(render_reused(values, "--is-upgrade"))
        self.assertEqual(job["spec"]["backoffLimit"], 0)


class MigrationJobRenderTests(unittest.TestCase):
    def test_disabled_by_default(self):
        for args in ((), ("--is-upgrade",)):
            with self.subTest(args=args):
                docs = render({}, *args)
                self.assertEqual(jobs(docs), [])
                self.assertNotIn("SKIP_MIGRATIONS", env_names(backend_env(docs)))

    def test_enabled_upgrade_renders_hook_and_skips_startup_migrations(self):
        docs = render(ENABLED, "--is-upgrade")
        (job,) = jobs(docs)
        self.assertEqual(job["metadata"]["annotations"]["helm.sh/hook"], "pre-upgrade")
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 3600)
        pod = job["spec"]["template"]["spec"]
        self.assertEqual(pod["restartPolicy"], "Never")
        (container,) = pod["containers"]
        self.assertEqual(container["command"], ["artifact-keeper", "db-migrate"])
        self.assertNotIn("ports", container)
        deployment_env = backend_env(docs)
        database_url = next(e for e in deployment_env if e["name"] == "DATABASE_URL")
        self.assertEqual(container["env"], [database_url])
        self.assertIn({"name": "SKIP_MIGRATIONS", "value": "true"}, deployment_env)

    def test_job_uses_the_backend_image(self):
        docs = render({"backend": {"migrationJob": {"enabled": True}, "image": {"tag": "9.9.9"}}}, "--is-upgrade")
        (job,) = jobs(docs)
        self.assertTrue(job["spec"]["template"]["spec"]["containers"][0]["image"].endswith(":9.9.9"))

    def test_enabled_install_keeps_startup_migrations(self):
        docs = render(ENABLED)
        self.assertEqual(len(jobs(docs)), 1)
        self.assertNotIn("SKIP_MIGRATIONS", env_names(backend_env(docs)))

    def test_backend_env_skip_migrations_renders_once(self):
        values = {"backend": {"migrationJob": {"enabled": True}, "image": NEW, "env": {"SKIP_MIGRATIONS": "false"}}}
        names = env_names(backend_env(render(values, "--is-upgrade")))
        self.assertEqual(names.count("SKIP_MIGRATIONS"), 1)
        self.assertIn({"name": "SKIP_MIGRATIONS", "value": "true"}, backend_env(render(values, "--is-upgrade")))

    def test_external_database_secret(self):
        values = {
            "backend": {"migrationJob": {"enabled": True}, "image": NEW},
            "postgres": {"enabled": False},
            "externalDatabase": {"existingSecret": "ext-db", "existingSecretKey": "url"},
        }
        (job,) = jobs(render(values, "--is-upgrade"))
        (env,) = job["spec"]["template"]["spec"]["containers"][0]["env"]
        self.assertEqual(env["valueFrom"]["secretKeyRef"], {"name": "ext-db", "key": "url"})

    def test_deadline_and_backoff_are_configurable(self):
        values = {"backend": {"migrationJob": {"enabled": True, "activeDeadlineSeconds": 7200, "backoffLimit": 0}, "image": NEW}}
        (job,) = jobs(render(values, "--is-upgrade"))
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 7200)
        self.assertEqual(job["spec"]["backoffLimit"], 0)

    def test_refuses_a_backend_without_db_migrate(self):
        for tag in ("1.12.3", "v1.12.0", "1.12.4-rc.1", "1.12.3@sha256:" + "0" * 64, "1.12", "1.12-dev"):
            with self.subTest(tag=tag):
                result = render_error({"backend": {"migrationJob": {"enabled": True}, "image": {"tag": tag}}})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("needs backend 1.13.0 or later", result.stderr)

    def test_refuses_an_old_tag_in_the_repository(self):
        image = {"repository": "ghcr.io/artifact-keeper/artifact-keeper-backend:1.12.3", "tag": "1.13.0"}
        result = render_error({"backend": {"migrationJob": {"enabled": True}, "image": image}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs backend 1.13.0 or later", result.stderr)

    def test_accepts_new_and_unversioned_tags(self):
        for tag in ("1.13.0", "1.13.0-rc.1", "1.14.2", "1.13", "dev", "sha-0123abc"):
            with self.subTest(tag=tag):
                (job,) = jobs(render({"backend": {"migrationJob": {"enabled": True}, "image": {"tag": tag}}}, "--is-upgrade"))
                self.assertTrue(job["spec"]["template"]["spec"]["containers"][0]["image"].endswith(":" + tag))


    def test_cosign_verifies_the_image_the_job_runs(self):
        image = {"tag": "1.13.3@sha256:" + "a" * 64}
        values = {"backend": {"migrationJob": {"enabled": True}, "image": image}, "cosign": {"enabled": True}}
        (job,) = jobs(render(values, "--is-upgrade"))
        (verify,) = pod(job)["initContainers"]
        self.assertEqual(verify["name"], "verify-image-signature")
        self.assertEqual(verify["command"][-1], pod(job)["containers"][0]["image"])
        self.assertNotIn("initContainers", pod(jobs(render(ENABLED, "--is-upgrade"))[0]))

    def test_mounts_extra_volumes_but_not_deployment_volumes(self):
        backend = {
            **ENABLED["backend"],
            "extraVolumes": [{"name": "db-ca", "secret": {"secretName": "db-ca"}}],
            "extraVolumeMounts": [
                {"name": "db-ca", "mountPath": "/etc/artifact-keeper/custom-ca", "readOnly": True},
                {"name": "storage", "mountPath": "/data/extra", "subPath": "extra"},
            ],
        }
        (job,) = jobs(render({"backend": backend}, "--is-upgrade"))
        self.assertEqual(pod(job)["volumes"], backend["extraVolumes"])
        self.assertEqual(pod(job)["containers"][0]["volumeMounts"], backend["extraVolumeMounts"][:1])

    def test_passes_migrations_ignore_missing(self):
        backend = {**ENABLED["backend"], "env": {"MIGRATIONS_IGNORE_MISSING": "true", "RUST_LOG": "debug"}}
        (job,) = jobs(render({"backend": backend}, "--is-upgrade"))
        env = pod(job)["containers"][0]["env"]
        self.assertIn({"name": "MIGRATIONS_IGNORE_MISSING", "value": "true"}, env)
        self.assertNotIn("RUST_LOG", env_names(env))

    def test_pod_annotations_and_affinity_follow_the_backend(self):
        affinity = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchExpressions": [{"key": "pool", "operator": "In", "values": ["db"]}]}]}}}
        backend = {**ENABLED["backend"], "podAnnotations": {"sidecar.example/inject": "true"}, "affinity": affinity}
        (job,) = jobs(render({"backend": backend}, "--is-upgrade"))
        self.assertEqual(job["spec"]["template"]["metadata"]["annotations"], {"sidecar.example/inject": "true"})
        self.assertEqual(pod(job)["affinity"], affinity)


if __name__ == "__main__":
    unittest.main()
