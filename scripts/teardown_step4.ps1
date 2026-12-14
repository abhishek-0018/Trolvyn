[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z][a-zA-Z0-9-]{0,127}$')][string]$StackName,
    [Parameter(Mandatory)][ValidatePattern('^\d{12}$')][string]$AccountId,
    [Parameter(Mandatory)][string]$Profile,
    [string]$Region = 'ap-south-1'
)

$ErrorActionPreference = 'Stop'
if ($PSCmdlet.ShouldProcess("$AccountId / $Region / $StackName", 'Delete the Step 4 CloudFormation stack and its lab data')) {
    $actual = aws sts get-caller-identity --profile $Profile --region $Region --query Account --output text
    if ($LASTEXITCODE -ne 0 -or $actual -ne $AccountId) {
        throw 'AWS account verification failed.'
    }
    aws cloudformation delete-stack --stack-name $StackName --profile $Profile --region $Region
    if ($LASTEXITCODE -ne 0) { throw 'CloudFormation did not accept the deletion.' }
    aws cloudformation wait stack-delete-complete --stack-name $StackName --profile $Profile --region $Region
    if ($LASTEXITCODE -ne 0) { throw 'CloudFormation did not confirm deletion.' }
    $dashboard = "$StackName-monitoring"
    $matches = aws cloudwatch list-dashboards --dashboard-name-prefix $dashboard --profile $Profile --region $Region --query 'DashboardEntries[].DashboardName' --output json
    if ($LASTEXITCODE -ne 0) { throw 'Stack deleted, but CloudWatch dashboard discovery failed.' }
    if (($matches | ConvertFrom-Json) -contains $dashboard) {
        aws cloudwatch delete-dashboards --dashboard-names $dashboard --profile $Profile --region $Region
        if ($LASTEXITCODE -ne 0) { throw 'Stack deleted, but CloudWatch dashboard deletion failed.' }
    }
    Write-Output 'Stack deleted. Review the separately managed release objects, flight token, and device certificate.'
}
