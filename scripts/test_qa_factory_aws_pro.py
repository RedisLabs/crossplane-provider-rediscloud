import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import qa_live as qa
import qa_factory_aws_pro as proof


class FactoryPair:
    """Small stateful fake with independent CR and HTTP representations."""

    def __init__(self):
        self.name = "xp-ci-123-1"
        self.account = "72"
        self.sub = self.db = False
        self.crs = {}
        self.requests = []
        self.events = []
        self.source = ["192.0.2.7/32"]
        self.acl_reads = {}
        self.lose_parent = False
        self.sibling = False
        self.wrong_child = False
        self.child_error = False
        self.replace_child = False
        self.retained_child_cr = False
        self.managed_id = 1
        self.block_parent_delete = False

    def request(self, method, path):
        assert method == "GET"
        self.requests.append(path)
        if path == "/subscriptions":
            rows = [{"id": 10, "name": self.name}] if self.sub else []
            return 200, {"accountId": self.account, "subscriptions": rows}
        if path == "/regions":
            return 200, {"regions": [{"provider": "AWS", "name": "us-east-1"}]}
        if path == "/payment-methods":
            return 200, {"paymentMethods": [{"id": 5}]}
        if path == "/subscriptions/10/databases?limit=1&offset=0":
            rows = [{"databaseId": 51, "name": "unrelated"}] if self.sibling and self.events else []
            return 200, {"accountId": self.account, "subscription": [{"subscriptionId": 10, "databases": rows}],
                         "_links": {"self": {"type": "GET"}}}
        raise AssertionError(path)

    def get_subscription(self, sub):
        assert sub == "10"
        self.requests.append("get-parent")
        return (200, {"id": 10, "name": self.name, "status": "active",
                      "cloudDetails": [{"provider": "AWS", "cloudAccountId": self.managed_id,
                                        "regions": [{"region": "us-east-1"}]}]}) if self.sub else (404, None)

    def get_database(self, sub, db):
        assert (sub, db) == ("10", "20")
        self.requests.append("get-child")
        if self.db:
            return 200, {"databaseId": 80 if self.wrong_child else 20, "name": self.name + "-db",
                         "status": "active", "security": {"sourceIps": self.source}}
        return (403 if self.child_error else 404), None

    def create_owned(self, manifest):
        resource = {"Subscription": qa.SUBSCRIPTION, "Database": qa.DATABASE}[manifest["kind"]]
        params = manifest["spec"]["forProvider"]
        assert manifest["spec"]["deletionPolicy"] == "Delete"
        if resource == qa.SUBSCRIPTION:
            assert params["cloudProvider"][0]["cloudAccountId"] == "1"
            self.sub = True
        else:
            assert params["subscriptionId"] == 10 and params["sourceIps"] == ["192.0.2.7/32"]
            self.db = True
        self.crs[resource] = True
        return "uid-" + resource

    def get(self, resource, name):
        assert name == self.name
        if not self.crs.get(resource):
            return None
        uid = "changed" if self.replace_child and resource == qa.DATABASE else "uid-" + resource
        return {"metadata": {"uid": uid, "finalizers": ["finalizer.managedresource.crossplane.io"]},
                "status": {"atProvider": {"id": "10" if resource == qa.SUBSCRIPTION else "10/20"},
                           "conditions": [{"type": t, "status": "True"} for t in ["Ready", "Synced"]]}}

    def delete_owned(self, resource, name, uid, namespace):
        assert name == self.name and uid == "uid-" + resource and namespace is None
        self.requests.append("delete-" + resource)
        if resource == qa.DATABASE:
            self.db = False
            self.sub = not self.lose_parent
        else:
            if self.block_parent_delete:
                raise AssertionError("parent was deleted")
            assert not self.db
            self.sub = False
        self.crs[resource] = resource == qa.DATABASE and self.retained_child_cr

    def require_deleted_event(self, uid, label):
        self.events.append(uid)

    def run(self):
        # Real qa_live helpers and actual orchestration, just fake network/kubectl operations.
        self.list_fixed_subscriptions_checked = Mock(return_value=[])
        for resource in ("rules", "roles", "users"):
            setattr(self, "list_acl_" + resource, self.acl_reads.get(resource, Mock(return_value=[])))
        self.install_provider_config = Mock()
        self.record_controller_evidence = Mock()
        deps = qa.Deps(self, self, "123-1")
        deps.timeouts = dict.fromkeys(deps.timeouts, 0)
        proof.run(deps, "72", "192.0.2.7/32")


class FactoryProofTests(unittest.TestCase):
    def test_order_and_controller_events(self):
        p = FactoryPair()
        p.run()
        child = p.requests.index("delete-" + qa.DATABASE)
        parent = p.requests.index("delete-" + qa.SUBSCRIPTION)
        self.assertEqual(p.requests[child+1:parent],
                         ["get-parent", "get-child", "get-parent", "/subscriptions/10/databases?limit=1&offset=0"])
        self.assertEqual(p.events, ["uid-" + qa.DATABASE, "uid-" + qa.SUBSCRIPTION])
        p.record_controller_evidence.assert_called_once_with(p.name)

    def test_wrong_account_or_nonempty_baseline_prevents_writes(self):
        for attr, val in (("account", "73"), ("sub", True)):
            with self.subTest(attr=attr):
                p = FactoryPair()
                setattr(p, attr, val)
                with self.assertRaises(qa.SuiteFailure):
                    p.run()
                p.install_provider_config.assert_not_called()
                self.assertEqual(p.crs, {})

    def test_parent_preserved_on_uncertain_child_or_parent(self):
        for attr in ("lose_parent", "sibling", "wrong_child", "child_error", "replace_child",
                     "retained_child_cr"):
            with self.subTest(attr=attr):
                p = FactoryPair()
                setattr(p, attr, True)
                p.block_parent_delete = True
                with self.assertRaises(qa.SuiteFailure):
                    p.run()
                self.assertNotIn("delete-" + qa.SUBSCRIPTION, p.requests)

    def test_parent_cleanup_requires_authenticated_account_and_exact_parent_read(self):
        for fault in ("denied account read", "wrong account", "denied parent read"):
            with self.subTest(fault=fault):
                p = FactoryPair()
                request = p.request
                get_subscription = p.get_subscription

                def account_read(method, path):
                    if path == "/subscriptions" and "delete-" + qa.SUBSCRIPTION in p.requests:
                        if fault == "denied account read":
                            return 403, None
                        if fault == "wrong account":
                            return 200, {"accountId": "73", "subscriptions": []}
                    return request(method, path)

                def parent_read(sub):
                    if fault == "denied parent read" and "delete-" + qa.SUBSCRIPTION in p.requests:
                        return 403, None
                    return get_subscription(sub)

                p.request = account_read
                p.get_subscription = parent_read
                with self.assertRaises(qa.SuiteFailure):
                    p.run()
                self.assertEqual(p.requests.count("delete-" + qa.SUBSCRIPTION), 1)
                self.assertEqual(p.events, ["uid-" + qa.DATABASE])

    def test_final_inventory_detects_residual_acl_after_both_crs_are_gone(self):
        for resource in ("rules", "roles", "users"):
            with self.subTest(resource=resource):
                p = FactoryPair()
                p.acl_reads[resource] = Mock(side_effect=[[], [{"id": 77, "name": "leftover"}]])
                with self.assertRaisesRegex(qa.SuiteFailure, "final account inventory differs"):
                    p.run()
                self.assertEqual(p.events, ["uid-" + qa.DATABASE, "uid-" + qa.SUBSCRIPTION])
                self.assertEqual(p.acl_reads[resource].call_count, 2)

    def test_cidr_mismatch_fails_even_after_clean_teardown(self):
        p = FactoryPair()
        p.source = ["0.0.0.0/0"]
        with self.assertRaisesRegex(qa.SuiteFailure, "source CIDR qualification failed"):
            p.run()
        self.assertFalse(p.db or p.sub)

    def test_wrong_cloud_fixture_is_refused_before_child(self):
        p = FactoryPair()
        p.managed_id = 2
        with self.assertRaises(qa.SuiteFailure):
            p.run()
        self.assertNotIn(qa.DATABASE, p.crs)

    def test_inventory_rejects_continuations(self):
        for metadata in ({"_links": {"next": {"href": "other"}}}, {"nextPageToken": "other"}):
            with self.assertRaises(qa.SuiteFailure):
                proof.without_self_link(metadata)

    def test_credential_projection_requirements(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "credentials"
            data = {"url": "https://qa.invalid/v1", "api_key": "a", "secret_key": "b"}
            path.write_text(json.dumps(data))
            path.chmod(0o600)
            with patch.object(qa, "matches_expected_qa_origin", return_value=True):
                self.assertEqual(proof.scoped_credentials(path), data)
                path.chmod(0o644)
                with self.assertRaises(qa.SuiteFailure):
                    proof.scoped_credentials(path)
                path.chmod(0o600)
                path.write_text(json.dumps({**data, "token": "fake"}))
                with self.assertRaises(qa.SuiteFailure):
                    proof.scoped_credentials(path)

    def test_admission_is_private_main_dispatch_only(self):
        with tempfile.TemporaryDirectory() as td:
            event = Path(td) / "event.json"
            event.write_text(json.dumps({"repository": {"private": True, "id": 101}}))
            env = dict(GITHUB_EVENT_PATH=str(event), GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted",
                       GITHUB_REF_PROTECTED="true", GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ID="10",
                       GITHUB_RUN_ATTEMPT="1", GITHUB_REPOSITORY_ID="101", QA_FACTORY_REPOSITORY_ID="101",
                       GITHUB_REF="refs/heads/main")
            self.assertEqual(proof.admit(env), "10-1")
            for key, val in (("GITHUB_REF", "refs/heads/topic"), ("GITHUB_EVENT_NAME", "pull_request"),
                             ("GITHUB_REF_PROTECTED", "false"), ("QA_FACTORY_REPOSITORY_ID", "12"),
                             ("RUNNER_ENVIRONMENT", "self-hosted"), ("GITHUB_REPOSITORY_ID", "102")):
                with self.assertRaises(qa.SuiteFailure):
                    proof.admit({**env, key: val})
            event.write_text(json.dumps({"repository": {"private": False, "id": 101}}))
            with self.assertRaises(qa.SuiteFailure):
                proof.admit(env)


if __name__ == "__main__":
    unittest.main()
