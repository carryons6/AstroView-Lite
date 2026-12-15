# Runs from the private staging folder. Never execute a script supplied by the ZIP.
param([Parameter(Mandatory=$true)][int]$ParentId, [switch]$SafeMode, [switch]$NewWindow)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$stage = [IO.Path]::GetFullPath($PSScriptRoot)
$root = [IO.Directory]::GetParent($stage).FullName
$exe = Join-Path $root 'AstroViewLite.exe'
$payload = Join-Path $stage 'AstroViewLite'
$backup = Join-Path $stage 'backup'
$ready = Join-Path $stage 'ready'
$commit = Join-Path $stage 'commit'
$lock = $null

function Assert-OnlyViewer {
    foreach ($p in @(Get-Process -Name AstroViewLite -ErrorAction SilentlyContinue)) {
        if ($p.Id -ne $ParentId -and $p.Path -eq $exe) {
            throw '请关闭本目录中其他 AstroView Lite 窗口后重试。'
        }
    }
}

function Move-AppItem([string]$From, [string]$To, [string]$Name) {
    $source = Join-Path $From $Name
    $target = Join-Path $To $Name
    if ($Name -eq '_internal') { [IO.Directory]::Move($source, $target) }
    else { [IO.File]::Move($source, $target) }
}

function Start-Viewer([string]$Status) {
    $flags = @($Status)
    if ($SafeMode) { $flags += '--safe-mode' }
    elseif ($NewWindow) { $flags += '--new-window' }
    Start-Process -FilePath $exe -WorkingDirectory $root -ArgumentList $flags -ErrorAction Stop
}

try {
    # Refuse to modify any folder other than the launching portable installation.
    $viewer = Get-Process -Id $ParentId
    if ([IO.Path]::GetFileName($stage) -notmatch '^\.avl-update-[a-z0-9_]+$' -or
        $viewer.Path -ne $exe -or -not [IO.File]::Exists((Join-Path $payload 'AstroViewLite.exe')) -or
        -not [IO.Directory]::Exists((Join-Path $payload '_internal'))) {
        throw '无法确认便携版更新目录。'
    }
    $lock = [IO.FileStream]::new((Join-Path $root '.avl-update.lock'), [IO.FileMode]::CreateNew,
        [IO.FileAccess]::ReadWrite, [IO.FileShare]::None, 1, [IO.FileOptions]::DeleteOnClose)
    Assert-OnlyViewer
    [IO.File]::WriteAllText($ready, 'ready')
    # The viewer must explicitly commit. A cancellation or crash leaves the app intact.
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    while (-not [IO.File]::Exists($commit)) {
        if (-not [IO.File]::Exists($ready) -or [DateTime]::UtcNow -gt $deadline) { exit 1 }
        Start-Sleep -Milliseconds 100
    }
} catch {
    [IO.File]::WriteAllText((Join-Path $stage 'error.txt'), $_.Exception.Message)
    exit 1
}

$saved = @()
$placed = @()
try {
    if (-not $viewer.WaitForExit(90000)) { throw '程序仍在运行，未替换文件。' }
    Assert-OnlyViewer
    $null = [IO.Directory]::CreateDirectory($backup)
    # Only the packaged app, runtime and launchers are managed. Keep all user files in place.
    $names = @('AstroViewLite.exe', '_internal', 'README.md', 'LICENSE', 'register_windows.ps1',
               '安全模式启动.bat', '注册FITS关联.bat', '取消FITS关联.bat')
    foreach ($name in $names) {
        if (-not (Test-Path -LiteralPath (Join-Path $payload $name))) { continue }
        $old = Join-Path $root $name
        if (Test-Path -LiteralPath $old) {
            if ([IO.File]::GetAttributes($old) -band [IO.FileAttributes]::ReparsePoint) {
                throw "无法更新链接 $name"
            }
            Move-AppItem $root $backup $name
            $saved += $name
        }
    }
    # Publish the executable last so a concurrent launch cannot see a mixed runtime.
    [array]::Reverse($names)
    foreach ($name in $names) {
        if (-not (Test-Path -LiteralPath (Join-Path $payload $name))) { continue }
        Move-AppItem $payload $root $name
        $placed += $name
    }
    Start-Viewer '--updated'
} catch {
    $message = $_.Exception.Message
    try {
        [array]::Reverse($placed)
        foreach ($name in $placed) { Move-AppItem $root $payload $name }
        [array]::Reverse($saved)
        foreach ($name in $saved) { Move-AppItem $backup $root $name }
        if ($viewer.HasExited) { Start-Viewer '--update-failed' }
    } catch {
        $message += [Environment]::NewLine + $_.Exception.Message
    }
    [IO.File]::WriteAllText((Join-Path $stage 'error.txt'), $message)
    Add-Type -AssemblyName System.Windows.Forms
    $null = [Windows.Forms.MessageBox]::Show("更新失败。$message" + [Environment]::NewLine +
        "更新记录及未还原的备份位于 $stage", 'AstroView Lite')
    exit 1
} finally {
    $lock.Dispose()
}
# Only the verified staging folder (including the previous program files) is disposable.
if ([IO.Directory]::GetParent($stage).FullName -eq $root -and
    [IO.Path]::GetFileName($stage) -match '^\.avl-update-[a-z0-9_]+$') {
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}
