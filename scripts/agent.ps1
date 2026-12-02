# Run directly from source; no pip install into the ArcGIS environment is needed.
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
$previousPythonPath = $env:PYTHONPATH
$previousPythonIOEncoding = $env:PYTHONIOENCODING
try {
    $env:PYTHONPATH = (Join-Path $repoRoot 'src') + [IO.Path]::PathSeparator + $previousPythonPath
    # PowerShell decodes native output using the console encoding; Python may otherwise use a different Windows code page.
    $env:PYTHONIOENCODING = [Console]::OutputEncoding.WebName
    & python -m arcgis_agent @args
    $agentExitCode = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPythonPath
    $env:PYTHONIOENCODING = $previousPythonIOEncoding
}
exit $agentExitCode
