# Prepare a CloudFront-hosted Step 4 change set

Use the [personal-account profile setup](setup-profile.md). AWS commands in this guide are for later, when prerequisites or staging are approved.

## Network and artifacts

Choose an existing VPC and a public subnet in `ap-south-1` with VPC DNS hostnames enabled, an internet gateway route and an available public IPv4 address for EC2. EC2 originates outbound package and AWS API requests during bootstrap. Its only inbound application rule comes from the AWS-managed CloudFront origin-facing IPv4 prefix list on port 8080. The prefix list consumes 55 ingress rule slots. [AWS-managed prefix lists](https://docs.aws.amazon.com/vpc/latest/userguide/working-with-aws-managed-prefix-lists.html)

```powershell
$region = 'ap-south-1'
$profile = 'trolvyn'
$cloudFrontPrefixListId = aws ec2 describe-managed-prefix-lists --filters 'Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing' --query 'PrefixLists[0].PrefixListId' --output text --profile $profile --region $region
$cloudFrontPrefixListId
```

Use a globally unique, private artifact bucket in Mumbai with SSE-S3 and public access blocked. The bucket is for release artifacts, while the default CloudFront URL serves the app from EC2. For a new bucket:

```powershell
$artifactBucket = 'YOUR_GLOBALLY_UNIQUE_ARTIFACT_BUCKET'
aws s3api create-bucket --bucket $artifactBucket --region $region --profile $profile --create-bucket-configuration "LocationConstraint=$region"
aws s3api put-public-access-block --bucket $artifactBucket --region $region --profile $profile --public-access-block-configuration 'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true'
```

Create a **Standard SecureString** in Systems Manager Parameter Store in Mumbai at `/trolvyn/step4/flight-token`, encrypted with the default `alias/aws/ssm` key. Generate a random token of at least 32 bytes and store it in the flight sender's secret store. The sender uses the HTTP `Authorization: Bearer <token>` header. Give CloudFormation the parameter name. [SSM SecureString encryption](https://docs.aws.amazon.com/systems-manager/latest/userguide/secure-string-parameter-kms-encryption.html)

## T01 and the Cognito prefix

Generate the T01 private key and CSR on the MQTT sender, outside the repository. AWS only needs the public CSR. If these files already exist, reuse them.

```powershell
$certDir = Join-Path $env:LOCALAPPDATA 'Trolvyn/T01'
New-Item -ItemType Directory -Path $certDir -Force | Out-Null
$key = Join-Path $certDir 'T01.key.pem'
$csr = Join-Path $certDir 'T01.csr.pem'
$cert = Join-Path $certDir 'T01.cert.pem'
if (Test-Path -LiteralPath $key) { throw 'T01 already has a local private key. Reuse its CSR.' }
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out $key
if ($LASTEXITCODE -ne 0) { throw 'Private key generation failed.' }
openssl req -new -key $key -subj '/CN=T01' -out $csr
if ($LASTEXITCODE -ne 0) { throw 'CSR generation failed.' }
$deviceCertArn = aws iot create-certificate-from-csr --certificate-signing-request "file://$csr" --set-as-active --certificate-pem-outfile $cert --query certificateArn --output text --region $region --profile $profile
if ($LASTEXITCODE -ne 0) { throw 'IoT certificate registration failed.' }
$iotEndpoint = aws iot describe-endpoint --endpoint-type iot:Data-ATS --query endpointAddress --output text --region $region --profile $profile
$deviceCertArn
$iotEndpoint
```

Keep key access limited to the MQTT sender identity. Configure that sender with the issued public certificate, private key, AWS trust root and client ID `T01`. The stack creates Thing T01 and attaches its policy and certificate, so check that it does not already exist. The policy permits only T01's task, command, ack and data topics as appropriate. [IoT CSR command](https://docs.aws.amazon.com/cli/latest/reference/iot/create-certificate-from-csr.html) · [AWS IoT server trust roots](https://docs.aws.amazon.com/iot/latest/developerguide/server-authentication.html)

Choose an available Cognito domain prefix for the invited dashboard users, for example `trolvyn-lab-<unique-suffix>`. Cognito supplies the managed sign-in hostname and uses the generated CloudFront URL as the callback. Choose an email address for the account-level budget alert.

## Stage and inspect

The following commands upload artifacts and stage **only** a new-stack change set. Fill in the placeholders. Set `$samProfile = 'trolvyn-sam'` if using the compatibility profile. The regular AWS CLI commands still use `trolvyn`.

```powershell
$stackName = 'trolvyn-step4'
$samProfile = $profile
$vpcId = 'vpc-...'
$appSubnet = 'subnet-...'
$flightTokenParameter = '/trolvyn/step4/flight-token'
$cognitoPrefix = 'YOUR_UNIQUE_COGNITO_PREFIX'
$budgetEmail = 'YOUR_BUDGET_EMAIL'
$releaseId = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss')
$releaseKey = "trolvyn-step4/$releaseId/ec2-release.tar.gz"
$changeSetName = "step4-review-$releaseId"

python -B scripts/package_step4.py
if ($LASTEXITCODE -ne 0) { throw 'Local package build failed.' }
aws s3 cp infra/.build/ec2-release.tar.gz "s3://$artifactBucket/$releaseKey" --sse AES256 --profile $profile --region $region
if ($LASTEXITCODE -ne 0) { throw 'EC2 archive upload failed.' }
sam package --template-file infra/template.yaml --s3-bucket $artifactBucket --s3-prefix "trolvyn-step4/$releaseId" --output-template-file infra/.build/packaged.yaml --profile $samProfile --region $region
if ($LASTEXITCODE -ne 0) { throw 'SAM artifact packaging failed.' }

$values = @{
    VpcId = $vpcId
    AppSubnetId = $appSubnet
    CloudFrontPrefixListId = $cloudFrontPrefixListId
    CognitoDomainPrefix = $cognitoPrefix
    ArtifactBucket = $artifactBucket
    ReleaseKey = $releaseKey
    FlightTokenParameter = $flightTokenParameter
    DeviceCertificateArn = $deviceCertArn
    IotEndpoint = $iotEndpoint
    BudgetEmail = $budgetEmail
}
$parameters = @($values.GetEnumerator() | ForEach-Object {
    @{ ParameterKey = $_.Key; ParameterValue = [string]$_.Value }
})
ConvertTo-Json -InputObject $parameters | Set-Content infra/.build/parameters.json -Encoding ascii

aws cloudformation create-change-set --stack-name $stackName --change-set-type CREATE --change-set-name $changeSetName --template-body file://infra/.build/packaged.yaml --parameters file://infra/.build/parameters.json --capabilities CAPABILITY_IAM --profile $profile --region $region
if ($LASTEXITCODE -ne 0) { throw 'CloudFormation rejected change-set creation.' }
aws cloudformation wait change-set-create-complete --stack-name $stackName --change-set-name $changeSetName --profile $profile --region $region
aws cloudformation describe-change-set --stack-name $stackName --change-set-name $changeSetName --query '{Id:ChangeSetId,Status:Status,ExecutionStatus:ExecutionStatus,Reason:StatusReason,Changes:Changes[].ResourceChange.{Action:Action,Name:LogicalResourceId,Type:ResourceType,Replacement:Replacement}}' --output json --profile $profile --region $region
```

A successful staging run reports `CREATE_COMPLETE` and `AVAILABLE`. The stack application resources are still pending. An organization-specific CloudFormation service role is optional and, if supplied, requires `iam:PassRole` for that role. [CreateChangeSet API](https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_CreateChangeSet.html)
