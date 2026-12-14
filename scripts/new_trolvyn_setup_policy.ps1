[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^\d{12}$')][string]$AccountId,
    [ValidatePattern('^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$')][string]$ArtifactBucket
)

$ErrorActionPreference = 'Stop'
if (-not $ArtifactBucket) { $ArtifactBucket = "trolvyn-step4-artifacts-$AccountId-ap-south-1" }
$infra = Join-Path (Split-Path -Parent $PSScriptRoot) 'infra'
$staging = Get-Content -LiteralPath (Join-Path $infra 'staging-policy.example.json') -Raw | ConvertFrom-Json
$setup = Get-Content -LiteralPath (Join-Path $infra 'prerequisite-policy.example.json') -Raw | ConvertFrom-Json
$staging.Statement = @($staging.Statement) + @($setup.Statement)
$json = $staging | ConvertTo-Json -Depth 15
$json.Replace('ACCOUNT_ID', $AccountId).Replace('ARTIFACT_BUCKET', $ArtifactBucket)
