<#
Make AstroView Lite the program that opens FITS files (.fits .fit .fts .fz)
for the current Windows user.

Usage:
  powershell -NoProfile -File scripts\register_windows.ps1
  powershell -NoProfile -File scripts\register_windows.ps1 -Exe D:\Apps\AstroViewLite\AstroViewLite.exe
  powershell -NoProfile -File scripts\register_windows.ps1 -Unregister

Writes only under HKCU\Software\Classes, so no administrator rights are
needed and machine-wide registrations (e.g. an installed program in
Program Files) are left untouched; -Unregister brings them back into effect.
If the user has explicitly picked another program via "Open with > Always",
Windows keeps that choice; the script reports it and explains what to click.
#>
[CmdletBinding()]
param(
    [string]$Exe,
    [switch]$Unregister
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 leaves $PSScriptRoot empty in advanced-script
# parameter defaults, so the default path is resolved here instead: the
# executable beside this script (portable package), else the build output.
if (-not $Exe) {
    $Exe = Join-Path $PSScriptRoot 'AstroViewLite.exe'
    if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) {
        $Exe = Join-Path $PSScriptRoot '..\artifacts\dist\AstroViewLite\AstroViewLite.exe'
    }
}
$progId = 'AstroViewLite.FITS'
$extensions = @('.fits', '.fit', '.fts', '.fz')
$classes = 'HKCU:\Software\Classes'
$application = "$classes\Applications\AstroViewLite.exe"

function Set-Default([string]$Key, [string]$Value) {
    if (-not (Test-Path -LiteralPath $Key)) { New-Item -Path $Key -Force | Out-Null }
    Set-Item -LiteralPath $Key -Value $Value
}

function Get-Default([string]$Key) {
    $item = Get-ItemProperty -LiteralPath $Key -ErrorAction SilentlyContinue
    if ($item -and $item.PSObject.Properties['(default)']) { return $item.'(default)' }
    return $null
}

function Get-UserChoice([string]$Extension) {
    $key = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\$Extension\UserChoice"
    $item = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
    if ($item -and $item.PSObject.Properties['ProgId']) { return $item.ProgId }
    return $null
}

Add-Type -Namespace AstroViewLite -Name Shell -MemberDefinition @'
[DllImport("shell32.dll")] public static extern void SHChangeNotify(int eventId, uint flags, IntPtr item1, IntPtr item2);
'@

if ($Unregister) {
    foreach ($extension in $extensions) {
        $key = "$classes\$extension"
        if ((Get-Default $key) -eq $progId) { Remove-ItemProperty -LiteralPath $key -Name '(default)' }
        if (Test-Path -LiteralPath "$key\OpenWithProgids") {
            Remove-ItemProperty -LiteralPath "$key\OpenWithProgids" -Name $progId -ErrorAction SilentlyContinue
        }
    }
    foreach ($key in @("$classes\$progId", $application)) {
        if (Test-Path -LiteralPath $key) { Remove-Item -LiteralPath $key -Recurse -Force }
    }
    [AstroViewLite.Shell]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
    Write-Host 'AstroView Lite is no longer registered for FITS files.'
    exit 0
}

if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) {
    throw "AstroViewLite.exe not found at $Exe. Build it with scripts\build_windows.ps1 or pass -Exe."
}
$Exe = (Resolve-Path -LiteralPath $Exe).Path
$command = '"{0}" "%1"' -f $Exe

Set-Default "$classes\$progId" 'FITS 图像'
Set-Default "$classes\$progId\DefaultIcon" ('"{0}",0' -f $Exe)
Set-Default "$classes\$progId\shell\open\command" $command

# Lets Windows list the program by name in "Open with".
Set-Default "$application\shell\open\command" $command
Set-ItemProperty -LiteralPath $application -Name 'FriendlyAppName' -Value 'AstroView Lite'
Set-Default "$application\SupportedTypes" ''

$overridden = @()
foreach ($extension in $extensions) {
    $key = "$classes\$extension"
    Set-Default $key $progId
    Set-Default "$key\OpenWithProgids" ''
    Set-ItemProperty -LiteralPath "$key\OpenWithProgids" -Name $progId -Value ''
    Set-ItemProperty -LiteralPath "$application\SupportedTypes" -Name $extension -Value ''
    $choice = Get-UserChoice $extension
    if ($choice -and $choice -ne $progId -and $choice -ne 'Applications\AstroViewLite.exe') {
        $overridden += "$extension (当前: $choice)"
    }
}
[AstroViewLite.Shell]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)

Write-Host "已注册: $Exe"
Write-Host ("文件类型: " + ($extensions -join ' '))
if ($overridden) {
    Write-Host ''
    Write-Host '以下类型已由你在 Windows 中手动指定了其他程序，需要再选一次：'
    $overridden | ForEach-Object { Write-Host "  $_" }
    Write-Host '右键一个此类文件 > 打开方式 > 选择其他应用 > AstroView Lite > 始终。'
}
