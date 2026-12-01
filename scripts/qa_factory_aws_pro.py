"""Qualify one Redis-managed AWS Pro pair on a private factory CI runner."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import sys

import qa_live as qa


class ProofFailure(qa.SuiteFailure):
    """An evidence failure with a fixed, publishable message."""


def require(condition, message):
    if not condition:
        raise ProofFailure(message)


def positive_id(value):
    require(type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,18}", str(value)),
            "invalid numeric identity")
    return str(value)


def source_host(value):
    try:
        network = ipaddress.IPv4Network(value, strict=True)
    except ValueError:
        raise ProofFailure("invalid database source CIDR") from None
    require(network.prefixlen == 32 and not network.network_address.is_unspecified,
            "a single approved IPv4 host is required")
    return str(network)


def admit(env):
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
    repo = event.get("repository") or {}
    require(env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and env.get("GITHUB_REF_PROTECTED") == "true" and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and repo.get("private") is True
            and positive_id(repo.get("id")) == positive_id(env.get("QA_FACTORY_REPOSITORY_ID"))
            and str(repo["id"]) == env.get("GITHUB_REPOSITORY_ID"),
            "private factory workflow on protected main required")
    return f"{positive_id(env.get('GITHUB_RUN_ID'))}-{positive_id(env.get('GITHUB_RUN_ATTEMPT'))}"


def scoped_credentials(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o077 == 0,
            "private credential file required")
    raw = json.loads(path.read_text())
    require(isinstance(raw, dict) and set(raw) == {"url", "api_key", "secret_key"}
            and all(type(v) is str and v.strip() for v in raw.values()),
            "expected scoped Cloud API credentials")
    require(qa.matches_expected_qa_origin(raw["url"]), "unverified QA API origin")
    return qa.normalize_credentials(raw)


def checked_body(cloud, path):
    code, body = cloud.request("GET", path)
    require(code == 200 and isinstance(body, dict), "authenticated Cloud read failed")
    return body


def without_self_link(body):
    # A self link describes the response. Any other HAL relation could hide another page.
    require(isinstance(body, dict), "malformed inventory")
    links = body.get("_links", {})
    require(isinstance(links, dict) and not set(links).difference({"self"}),
            "unverified inventory pagination")
    require(not set(body).intersection({"nextPageToken", "nextToken", "cursor", "truncated",
                                        "isTruncated", "hasNext"}), "unverified inventory pagination")
    return {k: v for k, v in body.items() if k != "_links"}


def inventory(cloud, account):
    body = without_self_link(checked_body(cloud, "/subscriptions"))
    require(positive_id(body.get("accountId")) == account, "account differs from factory record")
    require(not qa.validated_account_rows(body, "subscriptions"), "Pro subscriptions remain in account")
    require(not cloud.list_fixed_subscriptions_checked(), "Essentials subscriptions remain in account")
    return [sorted((str(row["id"]), row["name"]) for row in rows) for rows in
            (cloud.list_acl_rules(), cloud.list_acl_roles(), cloud.list_acl_users())]


def creation_parameters(cloud):
    regions = checked_body(cloud, "/regions").get("regions")
    require(isinstance(regions, list) and any(isinstance(r, dict) and r.get("provider") == "AWS"
            and r.get("name") == "us-east-1" for r in regions), "AWS us-east-1 unavailable")
    methods = checked_body(cloud, "/payment-methods").get("paymentMethods")
    require(isinstance(methods, list) and len(methods) == 1 and isinstance(methods[0], dict),
            "expected one factory payment method")
    return positive_id(methods[0].get("id"))


def ready_id(deps, state, resource, timeout):
    def ready():
        cr = deps.cluster.get(resource, state.run_name)
        if cr is None:
            return False
        require(cr["metadata"]["uid"] == state.owned_uids[(resource, state.run_name, None)],
                "created CR was replaced")
        if qa.strict_ready(cr):
            return qa.strict_identity(cr, resource)
        return False

    require(qa.wait_until(deps, "Ready and Synced", deps.timeouts[timeout], ready),
            "timed out waiting for Ready and Synced")
    identity = ready()
    require(identity, "managed resource identity changed")
    return identity


def check_parent(cloud, parent_id, name):
    code, row = cloud.get_subscription(parent_id)
    require(code == 200 and isinstance(row, dict) and str(row.get("id")) == parent_id
            and row.get("name") == name and row.get("status") == "active",
            "exact active parent read failed")
    details = row.get("cloudDetails")
    require(isinstance(details, list) and len(details) == 1 and isinstance(details[0], dict)
            and details[0].get("provider") == "AWS" and str(details[0].get("cloudAccountId")) == "1",
            "expected Redis-managed AWS subscription")
    regions = details[0].get("regions")
    require(isinstance(regions, list) and len(regions) == 1 and isinstance(regions[0], dict)
            and regions[0].get("region") == "us-east-1", "unexpected AWS subscription region")


def require_empty_children(cloud, account, parent_id):
    # For an empty collection the first page must already be terminal. Never follow links.
    page = without_self_link(checked_body(cloud, f"/subscriptions/{parent_id}/databases?limit=1&offset=0"))
    require(positive_id(page.get("accountId")) == account, "child inventory account differs")
    parents = page.get("subscription")
    require(isinstance(parents, list) and len(parents) == 1, "expected one parent in child inventory")
    parent = without_self_link(parents[0])
    require(str(parent.get("subscriptionId")) == parent_id and parent.get("databases") == [],
            "parent child inventory is nonempty or unverified")
    qa.validated_database_page(page, parent, [], set(), 0, 1, set(), {}, "database")


def wait_deleted(deps, state, resource, getter, positive_control):
    def gone():
        positive_control()
        code, _ = getter()
        require(code in (200, 404), "unexpected Cloud read during deletion")
        cr = deps.cluster.get(resource, state.run_name)
        if cr is not None:
            require(cr["metadata"]["uid"] == state.owned_uids[(resource, state.run_name, None)],
                    "CR replaced during deletion")
        return code == 404 and cr is None

    require(qa.wait_until(deps, "Cloud absence and CR finalization", deps.timeouts["delete"], gone),
            "Cloud absence and CR finalization timed out")
    deps.cluster.require_deleted_event(state.owned_uids[(resource, state.run_name, None)], resource)


def run(deps, account, cidr):
    state = qa.State(f"{qa.PREFIX}{deps.run_id}")
    baseline = inventory(deps.cloud, account)
    deps.log("authenticated factory account and empty subscription baseline verified")
    payment = creation_parameters(deps.cloud)
    deps.cluster.install_provider_config()
    sub = qa.subscription_manifest(state.run_name, payment, qa.choose_cidr(deps.run_id, set()))
    sub["spec"]["forProvider"]["cloudProvider"][0]["cloudAccountId"] = "1"
    sub["spec"]["deletionPolicy"] = "Delete"
    deps.log("creating AWS Pro subscription CR")
    qa.create_owned(deps, state, qa.SUBSCRIPTION, sub)
    parent_id = positive_id(ready_id(deps, state, qa.SUBSCRIPTION, "subscription"))
    check_parent(deps.cloud, parent_id, state.run_name)
    require_empty_children(deps.cloud, account, parent_id)
    deps.log("subscription Ready/Synced, finalizer present, exact Redis-managed AWS parent HTTP 200")
    db = qa.database_manifest(state.run_name, parent_id)
    db["spec"]["deletionPolicy"] = "Delete"
    params = db["spec"]["forProvider"]
    params.update(subscriptionId=int(parent_id), sourceIps=[cidr])
    deps.log("creating database CR with approved source CIDR")
    qa.create_owned(deps, state, qa.DATABASE, db)
    parts = ready_id(deps, state, qa.DATABASE, "database").split("/")
    require(len(parts) == 2 and parts[0] == parent_id, "database CR parent differs")
    child_id = positive_id(parts[1])
    code, row = deps.cloud.get_database(parent_id, child_id)
    require(code == 200 and isinstance(row, dict) and str(row.get("databaseId")) == child_id
            and row.get("name") == params["name"] and row.get("status") == "active",
            "exact active database read failed")
    security = row.get("security")
    allowed = security.get("sourceIps") if isinstance(security, dict) else None
    try:
        cidr_matches = isinstance(allowed, list) and len(allowed) == 1 and source_host(allowed[0]) == cidr
    except (ProofFailure, ValueError, TypeError):
        cidr_matches = False
    deps.log("database Ready/Synced, finalizer present, exact database HTTP 200")
    deps.log("approved source CIDR verified" if cidr_matches else "source CIDR mismatch; removing owned pair")
    deps.cluster.record_controller_evidence(state.run_name)
    qa.delete_owned(deps, state, qa.DATABASE, state.run_name)
    wait_deleted(deps, state, qa.DATABASE, lambda: deps.cloud.get_database(parent_id, child_id),
                 lambda: check_parent(deps.cloud, parent_id, state.run_name))
    check_parent(deps.cloud, parent_id, state.run_name)
    require_empty_children(deps.cloud, account, parent_id)
    deps.log("exact database HTTP 404, CR finalized, exact parent HTTP 200, child inventory empty")
    qa.delete_owned(deps, state, qa.SUBSCRIPTION, state.run_name)

    def account_control():
        body = checked_body(deps.cloud, "/subscriptions")
        require(str(body.get("accountId")) == account, "authenticated account control read failed")

    wait_deleted(deps, state, qa.SUBSCRIPTION, lambda: deps.cloud.get_subscription(parent_id), account_control)
    require(inventory(deps.cloud, account) == baseline, "final account inventory differs from baseline")
    deps.log("exact subscription HTTP 404, CR finalized, Pro/Essentials/ACL inventory matches baseline")
    require(cidr_matches, "source CIDR qualification failed; owned CR cleanup verified")


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--kubectl", default="kubectl")
    args.add_argument("--credentials-file", type=Path, required=True)
    opts = args.parse_args()
    try:
        opts.run_id = admit(os.environ)
        opts.context = qa.ALLOWED_CONTEXT
        account = positive_id(os.environ.get("QA_FACTORY_ACCOUNT_ID"))
        cidr = source_host(os.environ.get("QA_DB_SOURCE_CIDR", ""))
        creds = scoped_credentials(opts.credentials_file)
        run(qa.build_deps(opts, creds), account, cidr)
    except ProofFailure as err:
        print(f"AWS Pro qualification failed: {err}", file=sys.stderr)
        return 1
    except Exception:
        # Do not print arbitrary subprocess stderr, Cloud bodies, credentials, or IDs.
        # Private orchestration must retain the account record and independently recover it.
        print("AWS Pro qualification failed; private recovery must check residual resources", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
