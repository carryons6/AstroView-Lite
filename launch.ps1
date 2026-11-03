param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Paths)
$ErrorActionPreference = 'Stop'
$savedPythonPath = $env:PYTHONPATH
$savedPath = $env:PATH
$environment = Join-Path $env:USERPROFILE 'anaconda3\envs\astroview-release'
$python = Join-Path $environment 'python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = 'python' }
$qtBinaries = Join-Path $environment 'Library\bin'
try {
    $env:PYTHONPATH = Join-Path $PSScriptRoot 'src'
    if (Test-Path -LiteralPath $qtBinaries) {
        $env:PATH = $qtBinaries + [System.IO.Path]::PathSeparator + $env:PATH
    }
    & $python -m astroview_lite @Paths
    $exitCode = $LASTEXITCODE
}
finally {
    $env:PYTHONPATH = $savedPythonPath
    $env:PATH = $savedPath
}
exit $exitCode
