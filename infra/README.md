# Step 4 for a personal AWS account

The React dashboard and Python APIs run on one EC2 instance in Mumbai. CloudFront supplies the default `*.cloudfront.net` HTTPS URL and proxies the dashboard, flight API and live WebSocket. Cognito handles the separate dashboard login for invited operators.

## Data paths

- External flight app → CloudFront HTTPS `POST /api/flights` → EC2 → DynamoDB Flights, Tasks and Trace. Send one `text/csv` header and data row per request using the flight bearer token. The demo accepts the prescribed 25 rows and case order.
- T01 → AWS IoT Core → narrowly scoped IoT rules and Lambda → DynamoDB Telemetry, Alerts, Tasks, Positions and Trace. Each MQTT message carries its CSV header and one data row. Late rows are stored while the map follows the latest device timestamp.
- Browser → CloudFront → Cognito sign-in → EC2 live WebSocket and read API. The server signs short-lived browser session cookies and streams committed Trace records. Assets and backend are both served from EC2.

Viewer HTTPS terminates at CloudFront. The CloudFront-to-EC2 hop uses HTTP for this dummy-data lab. EC2 limits inbound traffic to the CloudFront origin-facing prefix list and Nginx checks a generated origin header. Caching is disabled for this origin so sessions and live requests are always handled by the app. The flight endpoint remains bearer-authenticated. [CloudFront default TLS certificate](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-cloudfront-distribution-viewercertificate.html) · [CloudFront WebSockets](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/distribution-working-with.websockets.html)

## Stack resources

- One Amazon Linux EC2 instance with IMDSv2, an encrypted 12 GiB gp3 volume, Nginx and the Python service.
- One CloudFront distribution, one origin security group, one Secrets Manager origin secret, and a Cognito user pool, managed sign-in domain and PKCE client.
- Six on-demand DynamoDB tables and two seven-day CloudWatch log groups.
- Thing T01, an existing certificate attachment, a policy limited to T01 topics, two IoT rules, a Python Lambda with table-specific IAM permissions and an encrypted failure queue.
- An account-level $50 monthly budget by default that emails at $40. The alert does not stop resources.

The template outputs the generated site, flight API, WebSocket and configured IoT endpoint. Neither the distribution nor the Cognito callback needs a user-supplied hostname. The existing private S3 bucket is for release artifacts.

## Login and staging

Use AWS CLI v2.32.0 or later and a current SAM CLI.

```powershell
aws login --profile trolvyn --region ap-south-1
aws sts get-caller-identity --profile trolvyn --region ap-south-1
```

See [personal-account login and SAM compatibility](setup-profile.md), then [prerequisites and no-execute staging](prerequisites.md). The staging role cannot execute the change set. The deployment step remains separate.

## Estimated monthly cost

Approximately **$13–18/month** at light usage for 730 hours in Mumbai. The estimated fixed baseline is about $13.32 for a t3.micro ($8.18), 12 GiB of gp3 ($1.09), one public IPv4 address ($3.65) and one Secrets Manager secret ($0.40). CloudFront, Cognito, IoT, DynamoDB, logging, storage, requests, and transfer can add usage charges. Estimate excludes applicable tax and extra CPU credits. [Mumbai EC2 rates](https://aws-pricing.com/t3.micro.html) · [Mumbai EBS rates](https://aws-pricing.com/ap-south-1.html) · [IPv4 pricing](https://aws.amazon.com/vpc/pricing/) · [Secrets Manager pricing](https://aws.amazon.com/secrets-manager/pricing/) · [CloudFront pricing](https://aws.amazon.com/cloudfront/pricing/)

## Local validation and teardown

```powershell
python -m pip install -r infra/requirements-test.txt
npm ci --prefix frontend
python -B scripts/package_step4.py
sam validate --lint --template-file infra/template.yaml --region ap-south-1
python -B -m unittest discover -s tests -v
```

The packaging script builds the React app, stages the Lambda source, and writes the EC2 archive under `infra/.build/`. It does not call AWS. The tests cover the local HTTP feed, DynamoDB emulation, IoT rule payloads and Cognito callback logic. EC2 bootstrap installs the checked-in standalone Nginx configuration, checks it before starting the service, and verifies `/health` through the origin listener. Plan a replacement instance or an explicit release rollout for future revisions.

After a separately approved deletion, the teardown script checks the target account and removes the stack, including the lab tables. The separately created bucket and objects, flight token, and registered device certificate remain.

```powershell
./scripts/teardown_step4.ps1 -StackName trolvyn-step4 -AccountId $accountId -Profile trolvyn -WhatIf
```
