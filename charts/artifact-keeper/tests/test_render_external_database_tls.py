"""Render coverage for opt-in TLS on external PostgreSQL clients."""
import os
from pathlib import Path
import subprocess
import unittest
from urllib.parse import parse_qs, urlsplit

import yaml


CHART = Path(__file__).resolve().parents[1]
CA_DIRECTORY = "/etc/artifact-keeper/postgres-tls"
CA_PATH = f"{CA_DIRECTORY}/ca.crt"
CA_VOLUME = "external-database-ca"


def run_helm(values):
    return subprocess.run(
        [os.environ.get("HELM", "helm"), "template", "ak", str(CHART),
         "--set", "secrets.existingSecret=render-test", "-f", "-"],
        input=yaml.safe_dump(values), capture_output=True, text=True, check=False,
    )


def external(tls):
    return {
        "postgres": {"enabled": False},
        "externalDatabase": {
            "host": "db.example.test",
            "existingSecret": "external-db",
            "tls": tls,
        },
    }


def pod(documents, suffix):
    return next(
        doc["spec"]["template"]["spec"]
        for doc in documents
        if doc["kind"] in ("Deployment", "Job")
        and doc["metadata"]["name"].endswith(suffix)
    )


def env(container):
    entries = container["env"]
    result = {entry["name"]: entry for entry in entries}
    if len(result) != len(entries):
        raise AssertionError("Container has duplicate environment names")
    return result


class ExternalDatabaseTlsTests(unittest.TestCase):
    def render(self, values):
        result = run_helm(values)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [doc for doc in yaml.safe_load_all(result.stdout) if doc]

    def assert_ca_mount(self, spec, key):
        container = spec["containers"][0]
        self.assertIn(
            {"name": CA_VOLUME, "mountPath": CA_DIRECTORY, "readOnly": True},
            container["volumeMounts"],
        )
        volume = next(vol for vol in spec["volumes"] if vol["name"] == CA_VOLUME)
        self.assertEqual(volume["secret"], {
            "secretName": "db-ca", "items": [{"key": key, "path": "ca.crt"}],
        })

    def test_unset_leaves_bundled_and_external_database_clients_alone(self):
        for values in ({}, external({}), external(None)):
            with self.subTest(values=values):
                documents = self.render(values)
                backend = pod(documents, "-backend")
                self.assertNotIn("PGSSLMODE", env(backend["containers"][0]))
                self.assertNotIn("PGSSLROOTCERT", env(backend["containers"][0]))
                self.assertNotIn(CA_VOLUME, {vol["name"] for vol in backend["volumes"]})
                dtrack = pod(documents, "-dtrack")
                jdbc = env(dtrack["containers"][0])["ALPINE_DATABASE_URL"]["value"]
                self.assertEqual(urlsplit(jdbc.removeprefix("jdbc:")).query, "")

    def test_verify_full_preserves_dsn_secret_and_mounts_ca_for_both_clients(self):
        values = external({"sslMode": "verify-full", "caSecret": "db-ca",
                           "caSecretKey": "issuer.pem"})
        documents = self.render(values)
        backend = pod(documents, "-backend")
        settings = env(backend["containers"][0])
        self.assertEqual(settings["PGSSLMODE"]["value"], "verify-full")
        self.assertEqual(settings["PGSSLROOTCERT"]["value"], CA_PATH)
        self.assertEqual(settings["DATABASE_URL"]["valueFrom"]["secretKeyRef"], {
            "name": "external-db", "key": "DATABASE_URL",
        })
        self.assert_ca_mount(backend, "issuer.pem")

        dtrack = pod(documents, "-dtrack")
        jdbc = env(dtrack["containers"][0])["ALPINE_DATABASE_URL"]["value"]
        self.assertEqual(parse_qs(urlsplit(jdbc.removeprefix("jdbc:")).query), {
            "sslmode": ["verify-full"], "sslrootcert": [CA_PATH],
        })
        self.assert_ca_mount(dtrack, "issuer.pem")

    def test_jdbc_options_are_added_when_endpoint_comes_from_a_secret(self):
        values = external({"sslMode": "verify-ca", "caSecret": "db-ca"})
        values["externalDatabase"]["host"] = ""
        dtrack = pod(self.render(values), "-dtrack")
        settings = env(dtrack["containers"][0])
        jdbc = settings["ALPINE_DATABASE_URL"]["value"]
        self.assertTrue(jdbc.startswith(
            "jdbc:postgresql://$(_DTRACK_DB_HOST):$(_DTRACK_DB_PORT)/"
        ))
        self.assertIn("?sslmode=verify-ca&sslrootcert=", jdbc)
        self.assert_ca_mount(dtrack, "ca.crt")

    def test_fleet_bootstrap_uses_the_same_mode_and_ca(self):
        values = external({"sslMode": "verify-full", "caSecret": "db-ca"})
        values["fleet"] = {
            "enabled": True,
            "instanceId": "tls-smoke",
            "storage": {"existingSecret": "fleet-storage"},
            "externalDatabaseBootstrap": {
                "host": "db.example.test",
                "existingSecret": "external-db",
                "adminSecret": "bootstrap-db-admin",
            },
        }
        bootstrap = pod(self.render(values), "-db-bootstrap")
        settings = env(bootstrap["containers"][0])
        self.assertEqual(settings["PGSSLMODE"]["value"], "verify-full")
        self.assertEqual(settings["PGSSLROOTCERT"]["value"], CA_PATH)
        self.assert_ca_mount(bootstrap, "ca.crt")

    def test_bundled_postgres_rejects_external_tls_in_fleet_mode(self):
        values = external({"sslMode": "verify-full", "caSecret": "db-ca"})
        values["postgres"]["enabled"] = True
        values["fleet"] = {
            "enabled": True, "instanceId": "tls-smoke",
            "storage": {"existingSecret": "fleet-storage"},
            "externalDatabaseBootstrap": {
                "host": "db.example.test", "existingSecret": "external-db",
                "adminSecret": "bootstrap-db-admin",
            },
        }
        result = run_helm(values)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("postgres.enabled=false", result.stderr)

    def test_bundled_postgres_rejects_external_tls_without_backend(self):
        result = run_helm({"backend": {"enabled": False},
                           "externalDatabase": {"tls": {"sslMode": "require"}}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("postgres.enabled=false", result.stderr)

    def test_jdbc_only_verification_still_requires_a_ca(self):
        values = external({"sslMode": "verify-full"})
        values["backend"] = {"enabled": False}
        result = run_helm(values)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("caSecret is required", result.stderr)

    def test_ca_requires_a_verifying_mode(self):
        for mode in ("", "disable", "prefer", "require"):
            with self.subTest(mode=mode):
                result = run_helm(external({"sslMode": mode, "caSecret": "db-ca"}))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("caSecret requires", result.stderr)

    def test_require_uses_tls_without_mounting_an_unspecified_ca(self):
        documents = self.render(external({"sslMode": "require"}))
        backend = pod(documents, "-backend")
        settings = env(backend["containers"][0])
        self.assertEqual(settings["PGSSLMODE"]["value"], "require")
        self.assertNotIn("PGSSLROOTCERT", settings)
        self.assertNotIn(CA_VOLUME, {vol["name"] for vol in backend["volumes"]})
        dtrack = pod(documents, "-dtrack")
        self.assertTrue(env(dtrack["containers"][0])["ALPINE_DATABASE_URL"]["value"]
                        .endswith("?sslmode=require"))

    def test_verification_requires_a_ca_and_rejects_misspelled_modes(self):
        for mode, error in (("verify-full", "caSecret is required"),
                            ("verify-ca", "caSecret is required"),
                            ("allow", "must be one of"),
                            ("verify_ful", "must be one of")):
            with self.subTest(mode=mode):
                result = run_helm(external({"sslMode": mode}))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)

    def test_rejects_conflicting_backend_environment_entries(self):
        for backend in (
            {"env": {"PGSSLMODE": "prefer"}},
            {"environmentSecrets": [
                {"name": "PGSSLROOTCERT", "secretName": "other", "secretKey": "ca"},
            ]},
        ):
            with self.subTest(backend=backend):
                values = external({"sslMode": "verify-full", "caSecret": "db-ca"})
                values["backend"] = backend
                result = run_helm(values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("duplicate backend environment setting", result.stderr)


if __name__ == "__main__":
    unittest.main()
