<#
Build the portable Windows app:
  artifacts/dist/AstroViewLite/AstroViewLite.exe       (folder, ready to run)
  artifacts/AstroViewLite-<version>-win64-portable.zip (the same folder, zipped)

Usage: powershell -NoProfile -File scripts/build_windows.ps1 [-Python C:\path\python.exe]

Runs the tests, builds with PyInstaller, then smoke-tests the frozen app with
only system DLLs on PATH. Nothing is installed; all output stays in artifacts/.
Keep the _internal folder next to AstroViewLite.exe when copying the app.
The frozen app keeps its settings in AstroViewLite.ini beside the executable.
This file must stay ASCII: Windows PowerShell 5.1 reads BOM-less scripts in
the ANSI code page.
#>
[CmdletBinding()]
param(
    [string]$Python = (Join-Path $env:USERPROFILE 'anaconda3\envs\astroview-release\python.exe')
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$build = Join-Path $root 'artifacts\build'
$dist = Join-Path $root 'artifacts\dist'
$spec = Join-Path $root 'artifacts\spec'
$appDirectory = Join-Path $dist 'AstroViewLite'
$executable = Join-Path $appDirectory 'AstroViewLite.exe'
$report = Join-Path $build 'smoke.json'
$package = Join-Path $root 'src\astroview_lite'

$names = @('PATH', 'PYTHONPATH', 'QT_QPA_PLATFORM', 'PYINSTALLER_CONFIG_DIR')
$saved = @{}
foreach ($name in $names) { $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }

Push-Location -LiteralPath $root
try {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw "Python not found at $Python. Pass -Python with an environment that has PySide6, NumPy, Astropy and PyInstaller."
    }
    $versionMatch = Select-String -LiteralPath (Join-Path $package '__init__.py') -Pattern '__version__\s*=\s*"([^"]+)"'
    if (-not $versionMatch) { throw 'Could not read __version__ from astroview_lite/__init__.py.' }
    $version = $versionMatch.Matches[0].Groups[1].Value
    $zip = Join-Path $root "artifacts\AstroViewLite-$version-win64-portable.zip"
    # Conda keeps Qt support DLLs in Library\bin; PyInstaller must see them.
    $condaBin = Join-Path (Split-Path -Parent $Python) 'Library\bin'
    if (Test-Path -LiteralPath $condaBin) { $env:PATH = $condaBin + ';' + $env:PATH }
    $env:PYTHONPATH = Join-Path $root 'src'
    $env:QT_QPA_PLATFORM = 'offscreen'
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $build 'pyinstaller-cache'
    New-Item -ItemType Directory -Force -Path $build, $dist, $spec | Out-Null

    Write-Host 'Running tests...'
    & $Python -m unittest discover -s tests
    if ($LASTEXITCODE -ne 0) { throw "Tests failed (exit $LASTEXITCODE); nothing was built." }

    Write-Host 'Building with PyInstaller...'
    $pyInstallerArguments = @(
        '-m', 'PyInstaller', '--noconfirm', '--clean', '--onedir', '--windowed',
        '--name', 'AstroViewLite',
        '--icon', (Join-Path $package 'assets\icon.ico'),
        '--paths', (Join-Path $root 'src'),
        '--add-data', ((Join-Path $package 'assets') + ';astroview_lite/assets'),
        '--workpath', $build, '--distpath', $dist, '--specpath', $spec
    )
    foreach ($module in @('matplotlib', 'scipy', 'IPython', 'pytest', 'tkinter', 'pandas',
                          'h5py', 'PIL', 'pyarrow', 'fsspec', 'dask', 'sep')) {
        $pyInstallerArguments += @('--exclude-module', $module)
    }
    $pyInstallerArguments += (Join-Path $PSScriptRoot 'frozen_entry.py')
    & $Python @pyInstallerArguments
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (exit $LASTEXITCODE)." }

    # PyInstaller supplies a clean onedir. Ship only installation instructions.
    $pluginsDir = Join-Path $appDirectory 'plugins'
    New-Item -ItemType Directory -Force -Path $pluginsDir | Out-Null
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'portable\plugins\README.txt') -Destination $pluginsDir

    Write-Host 'Smoke-testing the frozen app...'
    $env:PATH = (Join-Path $env:SystemRoot 'System32') + ';' + $env:SystemRoot
    [Environment]::SetEnvironmentVariable('PYTHONPATH', $null, 'Process')
    if (Test-Path -LiteralPath $report) { Remove-Item -LiteralPath $report -Force }
    $process = Start-Process -FilePath $executable -WorkingDirectory $appDirectory `
        -ArgumentList @('--smoke-test', ('"{0}"' -f $report)) -WindowStyle Hidden -PassThru
    $null = $process.Handle  # keep the handle so ExitCode is available afterwards
    if (-not $process.WaitForExit(120000)) {
        $process.Kill()
        throw 'The frozen smoke test did not finish within 120 seconds.'
    }
    if ($process.ExitCode -ne 0) { throw "Frozen smoke test failed (exit $($process.ExitCode)); see $report" }

    $settingsFile = Join-Path $appDirectory 'AstroViewLite.ini'
    if (Test-Path -LiteralPath $settingsFile) { Remove-Item -LiteralPath $settingsFile -Force }
    Copy-Item -LiteralPath (Join-Path $root 'README.md'), (Join-Path $root 'LICENSE'),
        (Join-Path $PSScriptRoot 'register_windows.ps1') -Destination $appDirectory -Force
    # Double-click launchers: FITS file association and safe mode (non-ASCII names, so copied by pattern).
    Copy-Item -Path (Join-Path $PSScriptRoot 'portable\*.bat') -Destination $appDirectory -Force

    Write-Host 'Zipping...'
    if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    # UTF-8 entry names with the zip Unicode flag, so the Chinese .bat names
    # unzip correctly on any system.
    [System.IO.Compression.ZipFile]::CreateFromDirectory($appDirectory, $zip,
        [System.IO.Compression.CompressionLevel]::Optimal, $true, [System.Text.Encoding]::UTF8)

    Write-Host "Portable app: $executable"
    Write-Host ("Portable zip: {0} ({1:N0} MB)" -f $zip, ((Get-Item -LiteralPath $zip).Length / 1MB))
}
catch {
    Write-Error -Message $_.Exception.Message -ErrorAction Continue
    exit 1
}
finally {
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process') }
    Pop-Location
}
exit 0
