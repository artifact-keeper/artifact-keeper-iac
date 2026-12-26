"""Pod token mounting is opt-in and independent for the web and backend pods."""

import os
from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1]


def render(**values):
    p = subprocess.run(
        [os.environ.get("HELM", "helm"), "template", "ak", str(CHART),
         "--set", "secrets.existingSecret=test-core", "-f", "-"],
        input=yaml.safe_dump(values), text=True, capture_output=True,
    )
    if p.returncode:
        raise ValueError(p.stderr)
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(p.stdout)
            if d and d["kind"] in ("ServiceAccount", "Deployment")}


def pod(docs, component):
    return docs["Deployment", "ak-artifact-keeper-" + component]["spec"]["template"]["spec"]


class ServiceAccounts(unittest.TestCase):
    def test_defaults(self):
        docs = render()
        self.assertEqual(pod(docs, "backend")["serviceAccountName"], "ak-artifact-keeper-backend")
        self.assertNotIn("serviceAccountName", pod(docs, "web"))
        self.assertNotIn(("ServiceAccount", "ak-artifact-keeper-web"), docs)
        for name in ("backend", "web", "scanner-adapter"):
            self.assertIs(pod(docs, name)["automountServiceAccountToken"], False)

    def test_web_created_account(self):
        docs = render(web={"serviceAccount": {"create": True, "annotations": {"example.org/key": "val"}},
                           "automountServiceAccountToken": True})
        web = pod(docs, "web")
        self.assertIs(web["automountServiceAccountToken"], True)
        self.assertIs(pod(docs, "backend")["automountServiceAccountToken"], False)
        self.assertEqual(web["serviceAccountName"], "ak-artifact-keeper-web")
        account = docs["ServiceAccount", web["serviceAccountName"]]
        self.assertEqual(account["metadata"]["annotations"], {"example.org/key": "val"})

    def test_external_accounts_and_backend_only_token(self):
        docs = render(backend={"serviceAccount": {"create": False, "name": "backend-external"},
                               "automountServiceAccountToken": True},
                      web={"serviceAccount": {"name": "web-external"}})
        for component in ("web", "backend"):
            name = component + "-external"
            self.assertEqual(pod(docs, component)["serviceAccountName"], name)
            self.assertNotIn(("ServiceAccount", name), docs)
        self.assertIs(pod(docs, "backend")["automountServiceAccountToken"], True)
        self.assertIs(pod(docs, "web")["automountServiceAccountToken"], False)

    def test_named_account_does_not_enable_token(self):
        docs = render(web={"serviceAccount": {"create": True, "name": "web-custom"}})
        self.assertIn(("ServiceAccount", "web-custom"), docs)
        self.assertEqual(pod(docs, "web")["serviceAccountName"], "web-custom")
        self.assertIs(pod(docs, "web")["automountServiceAccountToken"], False)

    def test_no_web_account_if_disabled(self):
        docs = render(web={"enabled": False, "serviceAccount": {"create": True, "name": "unused"}})
        self.assertNotIn(("ServiceAccount", "unused"), docs)

    def test_boolean_only(self):
        for name in ("backend", "web"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                render(**{name: {"automountServiceAccountToken": "false"}})
