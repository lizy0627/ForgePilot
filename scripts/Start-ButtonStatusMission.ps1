param([string]$ArtifactRoot = $env:FORGEPILOT_ARTIFACT_ROOT)
$ErrorActionPreference = 'Stop'
if (-not $ArtifactRoot) {
    $ArtifactRoot = Join-Path $PSScriptRoot '../../.fp'
}
$root = [IO.Path]::GetFullPath($ArtifactRoot)
if (-not [IO.Path]::IsPathRooted($root) -or $root.Length -gt 80) {
    throw 'ArtifactRoot must be a short absolute path'
}
$env:FORGEPILOT_ARTIFACT_ROOT = $root
& (Join-Path $PSScriptRoot 'Invoke-Desktop.cmd') -Action Start
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
