# Plan: deploy to the live EC2 instance without the PC

Status: proposal. Nothing here has been built, created in AWS, or tested.

## Goal

A cloud Claude session (PC off) changes code and opens a pull request. You review and merge it from your phone, start a **Deploy** workflow in GitHub, and approve it. GitHub then updates the running EC2 instance. No AWS keys are stored anywhere.

## How releases work today

- EC2 receives code only at first boot. UserData downloads `s3://<ArtifactBucket>/<ReleaseKey>`, extracts it to `/opt/trolvyn`, and runs `infra/bootstrap.sh`.
- The instance has no SSH and no Systems Manager access. Port 8080 is open only to CloudFront.
- `AppRole` can read only the single object `<ArtifactBucket>/<ReleaseKey>`.
- Changing `ReleaseKey` on the stack does not redeploy. UserData only runs on first boot, so a new release currently needs a replacement instance.
- `scripts/package_step4.py` builds `infra/.build/ec2-release.tar.gz` (dashboard, backend, model, configs) and stages the Lambda files.

## Chosen approach: in-place release through AWS Systems Manager

```
cloud session -> PR -> you merge to main (phone)
   -> you run "Deploy" in GitHub Actions -> you approve the "production" environment
   -> GitHub OIDC -> short-lived AWS role (no stored keys)
   -> tests + build -> upload release to S3 releases/<commit>.tar.gz
   -> SSM Run Command on the instance: infra/deploy_release.sh
      (download, checksum, back up, extract, install, nginx -t, restart, /health check, roll back on failure)
   -> workflow reports the health check result
```

Rejected: replacing the instance for every release. It is slower, causes minutes of downtime, and needs broad CloudFormation, EC2, IAM and CloudFront permissions in GitHub.

## Scope

Covered: the EC2 app, meaning the dashboard (`frontend/`), the HTTP/WebSocket backend, the dispatch model, and the Nginx and service files.

Not covered, still done from the PC with your approval:
- `infra/template.yaml` changes and the IoT Lambda code (`sam deploy`).
- Firmware, IoT policies and certificates.

Only `main` can be deployed. Under AGENTS.md, `prototype/physical-tug` stays off the live stack until the physical path has passed bench and floor tests.

## Steps

Each AWS step is shown to you first (resources, policy and cost), and runs only after your approval.

### Step 0: information from you (no changes)

1. AWS account ID. Confirm that the live stack is `trolvyn-step4-live` in `ap-south-1`.
2. The artifact bucket name and the current `ReleaseKey`.
3. How the live instance was last updated.
4. Which commit the live stack was deployed from. With the PC on, I compare the deployed template (`aws cloudformation get-template`) with `main`, because Step 3 updates the live stack from `main`'s template. Anything deployed but missing from `main` would be removed.
5. Whether the account already has an IAM OIDC provider for `token.actions.githubusercontent.com` (only one is allowed per account).

### Step 1: repository changes only (no AWS)

On a branch from `main`, as a pull request for you to review:

| File | Purpose |
|---|---|
| `infra/deploy_release.sh` | Runs on EC2. Downloads `releases/<commit>.tar.gz`, checks its SHA-256, backs up `/opt/trolvyn`, extracts, reinstalls Python requirements, installs the service and Nginx files, runs `nginx -t`, restarts `trolvyn` and `nginx`, and calls `/health` with the origin header. On any failure it restores the backup and restarts. Logs JSON with the release commit as `trace_id`. |
| `infra/github-deploy.yaml` | A separate small stack, `trolvyn-github-deploy`, containing the OIDC provider (unless one exists) and the deploy role. |
| `.github/workflows/deploy.yml` | Manual `workflow_dispatch`, environment `production`. Fails unless the ref is `refs/heads/main`. Jobs: Python tests, `npm ci` + dashboard build, firmware harness, package, upload, SSM command, wait for the result, print the health check. |
| `.github/workflows/test.yml` | The same tests on every pull request, with no AWS access, so cloud-session changes are checked before merge. |
| `infra/template.yaml` | `AppRole` changes for Step 3. |
| `scripts/teardown_step4.ps1`, `infra/README.md`, this file | Teardown and docs. |
| `tests/` | Checks for the workflow guard and the deploy script's rollback logic, run locally without AWS. |

The workflow files must reach `main` before GitHub can run them.

### Step 2: AWS, create `trolvyn-github-deploy` (needs approval)

Deploy role trust: OIDC token from `token.actions.githubusercontent.com`, audience `sts.amazonaws.com`, subject exactly `repo:abhishek-0018/Trolvyn:environment:production`. No other repository, branch or environment can assume it.

Deploy role permissions (nothing else):

| Action | Resource |
|---|---|
| `s3:PutObject` | `arn:aws:s3:::<ArtifactBucket>/releases/*` |
| `ssm:SendCommand` | document `AWS-RunShellScript` and the one instance ARN (tag `aws:cloudformation:stack-name = trolvyn-step4-live`) |
| `ssm:GetCommandInvocation`, `ssm:ListCommandInvocations` | `*` (these actions cannot be narrowed) |
| `cloudformation:DescribeStacks` | the `trolvyn-step4-live` stack, to look up the instance ID |

Session length: 1 hour maximum. No IAM, CloudFormation write, EC2, DynamoDB, IoT or Lambda permissions.

### Step 3: AWS, update `trolvyn-step4-live` (needs approval)

Two `AppRole` changes, previewed as a change set before anything runs:
1. `s3:GetObject` on `<ArtifactBucket>/releases/*`, in addition to the current `ReleaseKey`.
2. The managed policy `AmazonSSMManagedInstanceCore`, so the instance's Systems Manager agent (included in Amazon Linux 2023) can receive commands. It reaches SSM over the instance's existing outbound internet access.

Expected: an IAM policy update only, with no instance replacement and no downtime. If the change set shows anything else (for example, because the live stack differs from `main`), stop and report.

### Step 4: GitHub settings (you, on GitHub)

1. Settings → Environments → `production`: required reviewer = you; deployment branches = `main` only.
2. Repository variables (not secrets): `AWS_REGION`, `AWS_DEPLOY_ROLE_ARN`, `ARTIFACT_BUCKET`, `STACK_NAME`. No secrets are needed.
3. Install the Claude GitHub app on the repository for cloud sessions.

### Step 5: first run and checks (PC on, needs approval)

1. Deploy the current `main` unchanged. Expected: tests pass, release uploaded, SSM command succeeds, `/health` OK, dashboard still loads through CloudFront and signs in.
2. Confirm that a run from another branch is refused by the workflow guard and by the environment rule.
3. Optional, with separate approval: deploy a release whose health check fails on purpose, and confirm the automatic rollback. This briefly disrupts the live dashboard.

## Security notes

- No long-lived credentials in GitHub, cloud sessions or the repository. Each run gets 1-hour credentials after your approval.
- Anyone who can merge to `main` and approve `production` can deploy. Today that is only you.
- Releases are checked by SHA-256 on the instance before use.
- Secrets stay where they are: the flight token in SSM Parameter Store, the origin secret in Secrets Manager, read by the instance.

## Cost

- SSM Run Command: no charge.
- S3 release objects: a few MB each. A lifecycle rule expiring `releases/` after 30 days needs separate approval, as it changes the bucket.
- GitHub Actions minutes: about 5 per run, inside the free allowance for most accounts.
- The existing $50 budget alarm stays as is.

## Teardown

`scripts/teardown_step4.ps1` will also delete `trolvyn-github-deploy`. Release objects under `releases/` stay in the bucket, as release artifacts do today. Deleting them is a separate, approved step.

## Open questions for you

1. Step 0 items 1 to 5.
2. Are you the only person who will merge to `main`?
3. Should the pull-request test workflow (`test.yml`) be added even before deploys are set up?
