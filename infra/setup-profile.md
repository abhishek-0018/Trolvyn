# Sign in with the personal AWS account

Install [AWS CLI v2](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) version 2.32.0 or later and a current [SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/prerequisites.html). In PowerShell:

```powershell
aws login --profile trolvyn --region ap-south-1
aws sts get-caller-identity --profile trolvyn --region ap-south-1
sam --version
```

Complete the AWS Console sign-in in your browser. Use an IAM console user with the AWS-managed `SignInLocalDevelopmentAccess` policy and the project permissions you need. AWS stores short-lived credentials locally. The AWS login policy enables login, and project IAM policies grant access to AWS resources. [AWS login requirements](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html)

The preferred SAM commands take `--profile trolvyn --region ap-south-1`. Native SDK support requires Boto3 1.41.0 or later with AWS CRT. If an older SAM installation cannot load the login session, update SAM or configure a separate compatibility profile:

```powershell
aws configure set credential_process "aws configure export-credentials --profile trolvyn --format process" --profile trolvyn-sam
aws configure set region ap-south-1 --profile trolvyn-sam
aws sts get-caller-identity --profile trolvyn-sam --region ap-south-1
```

If using the compatibility profile, pass `--profile trolvyn-sam` to SAM. The SDK starts the credential process itself, so run the identity check above to verify the integration without printing credentials. [AWS credential-process compatibility](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html)

## Project permissions

For prerequisite creation and staging, an AWS administrator can generate the scoped project policy and attach it to a dedicated IAM user or role. Create `infra/.build` first if it is absent.

```powershell
New-Item -ItemType Directory -Path infra/.build -Force | Out-Null
./scripts/new_trolvyn_setup_policy.ps1 -AccountId 'YOUR_12_DIGIT_ACCOUNT_ID' |
    Set-Content infra/.build/trolvyn-setup-policy.json -Encoding ascii
```

The default bucket name is `trolvyn-step4-artifacts-ACCOUNT_ID-ap-south-1`. Use `-ArtifactBucket` to choose another bucket. The combined policy gives a dedicated setup identity access to create the private release bucket, flight-token parameter and CSR-backed IoT certificate, plus scoped artifact and change-set access. It explicitly denies stack execution. Attach it only to the designated setup identity. [CloudFormation access controls](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/control-access-with-iam.html)

After any separate deployment approval, use an execution identity with the required stack resource permissions. The setup identity remains for staging and review.
