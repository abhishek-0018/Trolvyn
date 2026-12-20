param(
    [string]$FlightUrl = 'https://dk3no3levtj8b.cloudfront.net/api/flights'
)

$root = Split-Path -Parent $PSScriptRoot
python (Join-Path $PSScriptRoot 'remote_sender.py') `
    --flight-url $FlightUrl `
    --flights (Join-Path $root 'data/flights.csv') `
    --tug (Join-Path $root 'data/tug.csv') `
    --interval 3 `
    --sample-start (Get-Date -Format 'yyyy-MM-ddTHH:mm:sszzz')
exit $LASTEXITCODE
