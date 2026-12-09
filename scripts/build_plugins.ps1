<#
Build the optional Windows plugin archive, independently of the portable app:
  powershell -NoProfile -File scripts/build_plugins.ps1 [-Python C:\path\python.exe]
  artifacts/AstroViewLite-<version>-win64-plugins.zip
Import this archive from the viewer's plugin manager.
The vendor binary must match the release runtime and sep_base's license notice.
#>
[CmdletBinding()]
param(
    [string]$Python = (Join-Path $env:USERPROFILE 'anaconda3\envs\astroview-release\python.exe'),
    [string]$PluginSource
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
if (-not $PluginSource) { $PluginSource = Join-Path $root 'plugin-examples' }
$artifacts = Join-Path $root 'artifacts'
$temporaryZip = Join-Path $artifacts ("plugins-" + [guid]::NewGuid().ToString('N') + '.tmp')
$originalPath = $env:PATH
try {
    $Python = (Resolve-Path -LiteralPath $Python).Path
    $condaBin = Join-Path (Split-Path -Parent $Python) 'Library\bin'
    if (Test-Path -LiteralPath $condaBin) { $env:PATH = $condaBin + ';' + $env:PATH }
    $details = & $Python -c 'import json, numpy, sep; print(json.dumps(dict(file=sep.__file__, sep=sep.__version__, numpy=numpy.__version__)))'
    if ($LASTEXITCODE -ne 0) { throw "Cannot import SEP and NumPy using $Python." }
    $runtime = ConvertFrom-Json -InputObject $details
    $sepFile = $runtime.file
    $sepVersion = $runtime.sep
    $numpyVersion = $runtime.numpy
    $binaryName = Split-Path -Leaf $sepFile
    if ($binaryName -ne 'sep.cp312-win_amd64.pyd' -or $sepVersion -ne '1.4.1' -or $numpyVersion -notlike '2.*') {
        throw "Expected SEP 1.4.1 for Windows x64 CPython 3.12 and NumPy 2; found $binaryName, SEP $sepVersion, NumPy $numpyVersion."
    }

    $versionMatch = Select-String -LiteralPath (Join-Path $root 'src\astroview_lite\__init__.py') -Pattern '__version__\s*=\s*"([^"]+)"'
    if (-not $versionMatch) { throw 'Could not read the app version.' }
    $version = $versionMatch.Matches[0].Groups[1].Value
    $zip = Join-Path $artifacts "AstroViewLite-$version-win64-plugins.zip"
    $entries = [ordered]@{}
    foreach ($id in @('png_export', 'sep_base', 'sep_centroid', 'sep_hud', 'moving_target', 'observatory_sites')) {
        foreach ($name in @('plugin.json', "$id.py")) {
            $entries["$id/$name"] = Join-Path $PluginSource "$id\$name"
        }
    }
    foreach ($name in @('NOTICE.txt', 'AUTHORS.md', 'BSD_LICENSE.txt', 'GPL-3.0.txt', 'LGPL_LICENSE.txt', 'MIT_LICENSE.txt')) {
        $entries["sep_base/licenses/$name"] = Join-Path $PluginSource "sep_base\licenses\$name"
    }
    $entries["sep_base/vendor/$binaryName"] = $sepFile

    New-Item -ItemType Directory -Force -Path $artifacts | Out-Null
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::Open($temporaryZip, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($entry in $entries.GetEnumerator()) {
            $null = [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $archive, $entry.Value, $entry.Key, [System.IO.Compression.CompressionLevel]::Optimal)
        }
    } finally { $archive.Dispose() }
    Move-Item -LiteralPath $temporaryZip -Destination $zip -Force
    Write-Host "Plugin zip: $zip"
}
catch {
    Write-Error -Message $_.Exception.Message -ErrorAction Continue
    exit 1
}
finally {
    $env:PATH = $originalPath
    if (Test-Path -LiteralPath $temporaryZip) { Remove-Item -LiteralPath $temporaryZip -Force }
}
exit 0
