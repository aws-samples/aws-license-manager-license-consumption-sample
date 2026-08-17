# Distribute Bedrock Licenses to an AWS Organization

Sample script that distributes received AWS License Manager licenses whose name
contains **"Bedrock"** to your entire AWS Organization and activates each grant.

## Overview

When you subscribe to an Amazon Bedrock offering that is delivered as an AWS
License Manager managed entitlement, the license is *received* by a single
account. Before member accounts in your organization can consume it, the license
must be **distributed** to them as a grant and then **activated**.

`distribute_bedrock_licenses.py` automates that for every received Bedrock
license:

1. Lists received licenses (`ListReceivedLicenses`); skips `EXPIRED`/`DELETED`.
2. Keeps only licenses whose `LicenseName` or `ProductName` contains the
   case-insensitive filter `bedrock` (see [Configuration](#configuration)).
3. Uses your organization ARN (`DescribeOrganization`) as the grant principal.
4. Creates the org grant (`CreateGrant`); re-runs reuse the existing grant, so
   the script is idempotent.
5. Waits for the distribution workflow to complete (`GetGrant`).
6. Activates the grant (`CreateGrantVersion`, `Status=ACTIVE`).

## Who should run this, and where

- Run from the AWS Organizations **management account** (formerly "master
  account") or a **License Manager delegated administrator** account. These are
  the only accounts that can distribute grants to the whole organization.
- The account must be the one that **received** the Bedrock licenses.
- The script pins the License Manager client to **`us-east-1`**, the home region
  for these licenses. Run it with credentials for that account/region.

## Default behavior

By default the script distributes **only Bedrock licenses** (name contains
`bedrock`) to the **entire organization**, and activates each grant. Licenses
that don't match the filter are counted and skipped.

## Prerequisites

- Python 3.8+
- `pip install -r requirements.txt` (installs `boto3`)
- AWS credentials for the management or delegated-admin account, e.g. via
  `AWS_PROFILE`, environment variables, or an assumed role.

### Required IAM permissions

```
organizations:DescribeOrganization
license-manager:ListReceivedLicenses
license-manager:ListDistributedGrants
license-manager:GetGrant
license-manager:CreateGrant
license-manager:CreateGrantVersion
```

## Usage

```bash
pip install -r requirements.txt
python distribute_bedrock_licenses.py
```

The script logs each license it processes and prints a summary of how many were
distributed+activated, already distributed, ignored, or failed. Its exit code is
`0` when nothing failed, `1` if any license failed, and `2` on setup errors.

## Configuration

Edit the constants at the top of the script:

- `NAME_FILTER` — case-insensitive substring matched against the license name.
  Set it to `""` to distribute **all** received licenses.
- `POLL_INTERVAL` / `TIMEOUT` — distribution-workflow polling cadence and cap.
- `ORG_RETRY_MAX_WAIT` / `ORG_RETRY_BACKOFF_CAP` — see below.

## Re-runs and idempotency

The script is safe to re-run. Already-distributed licenses reuse their existing
org grant, and grants that are already `ACTIVE` are left untouched.

## Organization grant concurrency

License Manager caps how many organization-wide grant activities run
concurrently. When that cap is reached, `CreateGrant`/`CreateGrantVersion` return
a retriable error; the script waits for in-flight activities to complete and
retries automatically with exponential backoff (30s, doubling to a 300s cap, up
to `ORG_RETRY_MAX_WAIT` seconds total), so large batches complete without manual
intervention.

## Reference

- [AWS License Manager documentation](https://docs.aws.amazon.com/license-manager/index.html)
