#!/usr/bin/env python3
"""One-liner: Distributes received AWS License Manager licenses whose name contains "Bedrock" to your whole AWS Organization and activates each grant.

Distribute received AWS License Manager licenses whose name contains "Bedrock"
to the caller's AWS Organization, wait for each distribution to complete, then
activate the grants.

Usage:
    python distribute_bedrock_licenses.py

The script:
    1. Lists every received license (ListReceivedLicenses); skips EXPIRED/DELETED.
    2. Keeps only licenses whose LicenseName or ProductName contains NAME_FILTER
       (case-insensitive); logs how many matched vs. were excluded.
    3. Uses the organization ARN (DescribeOrganization) as the grant principal.
    4. create_grant -> PENDING_WORKFLOW (already-distributed licenses reuse the
       existing org grant, making re-runs idempotent).
    5. Polls get_grant until the distribution workflow leaves PENDING_WORKFLOW.
    6. create_grant_version Status=ACTIVE (ActivationOverrideBehavior=
       ALL_GRANTS_PERMITTED_BY_ISSUER); does not wait for activation to finish.

License Manager caps concurrent organization grant activities; when that cap is
reached the script waits for in-flight activities and retries automatically.
"""

import sys
import time
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError


NAME_FILTER = "bedrock"  # case-insensitive substring matched against the license name
WORKFLOW_IN_PROGRESS = {"PENDING_WORKFLOW"}
FAILED_STATES = {"REJECTED", "FAILED_WORKFLOW", "DELETED", "PENDING_DELETE"}
IGNORED_LICENSE_STATES = {"EXPIRED", "DELETED"}
DUPLICATE_HINTS = ("already has a grant", "duplicate", "already exist",
                   "already distributed", "conflict")
POLL_INTERVAL = 30
TIMEOUT = 3600

# create_grant/create_grant_version return a retriable error when License Manager's
# cap on concurrent org grant activities is reached; with_org_retry waits and retries.
ORG_ACTIVITY_IN_PROGRESS_HINT = "too many concurrent org grants"
ORG_RETRY_MAX_WAIT = 1800
ORG_RETRY_BACKOFF_CAP = 300


def log(msg):
    print("%s  %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def license_id_from_arn(arn):
    """Handle both 'license/l-...' and 'license:l-...' ARN forms."""
    return arn.replace("/", ":").rsplit(":", 1)[-1]


def license_name(lic):
    """Human-readable name for logging: LicenseName, else ProductName, else '?'."""
    return lic.get("LicenseName") or lic.get("ProductName") or "?"


def matches_name_filter(lic):
    """True if LicenseName or ProductName contains NAME_FILTER (case-insensitive)."""
    names = (lic.get("LicenseName") or "", lic.get("ProductName") or "")
    return any(NAME_FILTER in name.lower() for name in names)


def parent_grant_arn(lic):
    """The license records its source grant ARN in LicenseMetadata['grantArn']."""
    for md in lic.get("LicenseMetadata", []):
        if md.get("Name") == "grantArn":
            return md.get("Value")
    return None


def is_duplicate_error(exc):
    code = exc.response.get("Error", {}).get("Code", "")
    message = exc.response.get("Error", {}).get("Message", "")
    blob = ("%s %s" % (code, message)).lower()
    return any(hint in blob for hint in DUPLICATE_HINTS)


def is_org_activity_in_progress(exc):
    """True when the call hit License Manager's cap on concurrent org grant activities."""
    if not isinstance(exc, ClientError):
        return False
    err = exc.response.get("Error", {})
    blob = ("%s %s" % (err.get("Code", ""), err.get("Message", ""))).lower()
    return ORG_ACTIVITY_IN_PROGRESS_HINT in blob


def with_org_retry(fn, what):
    """Run fn(), retrying while the org grant activity cap is reached (up to ORG_RETRY_MAX_WAIT)."""
    delay = POLL_INTERVAL
    waited = 0
    while True:
        try:
            return fn()
        except ClientError as exc:
            if not (is_org_activity_in_progress(exc) and waited < ORG_RETRY_MAX_WAIT):
                raise
            log("    ⏳ organization grant activity at capacity; retrying %s in %ds (%ds elapsed)"
                % (what, delay, waited))
            time.sleep(delay)
            waited += delay
            delay = min(delay * 2, ORG_RETRY_BACKOFF_CAP)


def discover_organization_arn(orgs):
    org = orgs.describe_organization()["Organization"]
    log("🏢 organization: %s (%s)" % (org.get("Id"), org["Arn"]))
    return org["Arn"]


def list_received_licenses(lm):
    licenses = []
    token = None
    while True:
        kwargs = {"NextToken": token} if token else {}
        resp = lm.list_received_licenses(**kwargs)
        licenses.extend(resp.get("Licenses", []))
        token = resp.get("NextToken")
        if not token:
            return licenses


def find_distributed_grant(lm, license_arn, principal):
    """Find the existing org grant ARN for this license + grantee principal."""
    filters = [
        {"Name": "LicenseArn", "Values": [license_arn]},
        {"Name": "GranteePrincipalARN", "Values": [principal]},
    ]
    token = None
    while True:
        kwargs = {"Filters": filters}
        if token:
            kwargs["NextToken"] = token
        resp = lm.list_distributed_grants(**kwargs)
        for grant in resp.get("Grants", []):
            return grant["GrantArn"]
        token = resp.get("NextToken")
        if not token:
            return None


def operations_from_parent(parent):
    """Parent grant operations minus CreateGrant."""
    ops = parent.get("AllowedOperations") or parent.get("GrantedOperations") or []
    return [op for op in ops if op != "CreateGrant"]


def create_grant(lm, lic, principal, operations, name):
    """Returns the grant ARN, or None if the license was already distributed."""
    arn = lic["LicenseArn"]
    home_region = lic.get("HomeRegion") or lm.meta.region_name

    log("📦 Distributing license to the organization")
    log("    grant name : %s" % name)
    log("    license    : %s" % arn)
    log("    home region: %s" % home_region)
    log("    principal  : %s" % principal)
    log("    operations : %s" % ", ".join(operations))

    try:
        resp = with_org_retry(lambda: lm.create_grant(
            ClientToken=str(uuid.uuid4()),
            GrantName=name,
            LicenseArn=arn,
            Principals=[principal],
            HomeRegion=home_region,
            AllowedOperations=operations,
        ), "distribution")
    except ClientError as exc:
        if is_duplicate_error(exc):
            existing = find_distributed_grant(lm, arn, principal)
            if existing:
                log("    ↩️  already distributed; using existing grant %s" % existing)
                return existing
            log("    ↩️  already distributed but existing grant not found; skipping")
            return None
        raise
    log("    ✅ grant created: %s (version %s)" % (resp["GrantArn"], resp.get("Version")))
    return resp["GrantArn"]


def wait_for_workflow(lm, grant_arn, what):
    log("    ⏳ waiting for %s to complete (timeout %ds)..." % (what, TIMEOUT))
    start = time.monotonic()
    deadline = start + TIMEOUT
    last_status = None
    while True:
        grant = lm.get_grant(GrantArn=grant_arn)["Grant"]
        status = grant.get("GrantStatus")
        if status != last_status:
            log("    status: %s" % status)
            last_status = status
        if status in FAILED_STATES:
            raise RuntimeError("%s failed (status=%s): %s"
                               % (what, status, grant.get("StatusReason") or "no reason"))
        if status not in WORKFLOW_IN_PROGRESS:
            log("    ✅ %s complete (status=%s)" % (what, status))
            return grant
        if time.monotonic() >= deadline:
            raise RuntimeError("timed out after %ds; still %s" % (TIMEOUT, status))
        log("    💓 still %s (%ds elapsed); next check in %ds"
            % (status, int(time.monotonic() - start), POLL_INTERVAL))
        time.sleep(POLL_INTERVAL)


def activate_grant(lm, grant):
    """Returns True if an activation was issued, False if already ACTIVE."""
    if grant.get("GrantStatus") == "ACTIVE" or grant.get("GrantStatus") == "WORKFLOW_COMPLETED":
        log("    ℹ️  grant already ACTIVE; nothing to do")
        return False
    log("    🚀 activating grant...")
    resp = with_org_retry(lambda: lm.create_grant_version(
        ClientToken=str(uuid.uuid4()),
        GrantArn=grant["GrantArn"],
        Status="ACTIVE",
        SourceVersion=grant.get("Version"),
        Options={"ActivationOverrideBehavior": "ALL_GRANTS_PERMITTED_BY_ISSUER"},
    ), "activation")
    log("    🎉 activation submitted (version %s)" % resp.get("Version"))
    return True


def process(lm, lic, principal):
    """Returns 'done', 'skipped', 'ignored', or 'failed'."""
    arn = lic["LicenseArn"]
    license_id = license_id_from_arn(arn)
    log("─" * 70)
    log("🔎 license: %s (%s)" % (license_id, license_name(lic)))

    status = lic.get("Status")
    if status in IGNORED_LICENSE_STATES:
        log("    ⏭️  license status is %s; ignoring" % status)
        return "ignored"

    grant_arn = parent_grant_arn(lic)
    if not grant_arn:
        log("    ✖ no parent grant ARN in license metadata; cannot distribute.")
        return "failed"

    try:
        parent = lm.get_grant(GrantArn=grant_arn)["Grant"]
        operations = operations_from_parent(parent)
        if not operations:
            log("    ✖ parent grant has no distributable operations (only CreateGrant?).")
            return "failed"
        name = "Grant to my organization"

        new_grant_arn = create_grant(lm, lic, principal, operations, name)
        if new_grant_arn is None:
            return "skipped"
        grant = wait_for_workflow(lm, new_grant_arn, "distribution")
        activate_grant(lm, grant)
        log("    ✔ done: %s" % license_id)
        return "done"
    except (ClientError, BotoCoreError, RuntimeError) as exc:
        log("    ✖ failed for '%s': %s" % (license_id, exc))
        return "failed"


def main():
    log("🔐 AWS License Manager — distributing received licenses matching %r" % NAME_FILTER)
    started = time.time()

    lm = boto3.client("license-manager", region_name="us-east-1")
    orgs = boto3.client("organizations")
    try:
        principal = discover_organization_arn(orgs)
        licenses = list_received_licenses(lm)
    except (ClientError, BotoCoreError) as exc:
        log("setup failed: %s" % exc)
        return 2

    if not licenses:
        log("no received licenses found in this region; nothing to do.")
        return 0

    total_received = len(licenses)
    licenses = [lic for lic in licenses if matches_name_filter(lic)]
    log("found %d received license(s); %d match name filter %r, %d excluded"
        % (total_received, len(licenses), NAME_FILTER, total_received - len(licenses)))
    if not licenses:
        log("no licenses matched name filter %r; nothing to do." % NAME_FILTER)
        return 0

    results = [process(lm, lic, principal) for lic in licenses]
    done = results.count("done")
    skipped = results.count("skipped")
    ignored = results.count("ignored")
    failed = results.count("failed")

    log("═" * 70)
    log("📊 Summary: %d distributed+activated, %d already distributed, "
        "%d ignored (expired/deleted), %d failed, %d matched total"
        % (done, skipped, ignored, failed, len(licenses)))
    log("    elapsed: %.1fs" % (time.time() - started))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
