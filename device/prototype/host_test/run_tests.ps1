# Builds the host-side firmware harness with g++ and runs every scenario in its own process.
# Usage: powershell -ExecutionPolicy Bypass -File device\prototype\host_test\run_tests.ps1 [scenario ...]
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Scenario)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$build = Join-Path $here 'build'
New-Item -ItemType Directory -Force $build | Out-Null
$exe = Join-Path $build 'harness.exe'

& g++ -std=c++17 -Wall -O1 -static -I (Join-Path $here 'stubs') (Join-Path $here 'harness.cpp') -o $exe
if ($LASTEXITCODE -ne 0) { Write-Error 'Build failed'; exit 1 }

if (-not $Scenario) { $Scenario = & $exe --list }
$failed = @()
foreach ($name in $Scenario) {
    & $exe $name
    if ($LASTEXITCODE -ne 0) { $failed += $name }
    Write-Output ''
}
if ($failed) {
    Write-Output "FAILED scenarios ($($failed.Count) of $($Scenario.Count)): $($failed -join ', ')"
    exit 1
}
Write-Output "All $($Scenario.Count) scenarios passed."
