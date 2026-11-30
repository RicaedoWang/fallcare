# wpd_rename.ps1 -- rename ONE file on the CanMV board over MTP/WPD.
# Writes nothing except the new name; no content is modified, nothing is deleted.
# Reversible: run again with -From / -To swapped.
#
# Example:
#   powershell -ExecutionPolicy Bypass -File .\tools\wpd_rename.ps1 -Path "sdcard/main.py" -NewName "main_demo.py"
param(
    [Parameter(Mandatory=$true)][string]$Path,
    [Parameter(Mandatory=$true)][string]$NewName
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
})[0]

function Await($op, [Type]$resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    if (-not $task.Wait(20000)) { throw "WinRT call timed out" }
    return $task.Result
}

function AwaitAction($op) {
    $task = $asTaskAction.Invoke($null, @($op))
    if (-not $task.Wait(20000)) { throw "WinRT action timed out" }
}

[Windows.Devices.Enumeration.DeviceInformation, Windows.Devices.Enumeration, ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Portable.StorageDevice, Windows.Devices.Portable, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFolder, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.NameCollisionOption, Windows.Storage, ContentType=WindowsRuntime] | Out-Null

$selector = [Windows.Devices.Portable.StorageDevice]::GetDeviceSelector()
$devs = Await ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($selector)) `
              ([Windows.Devices.Enumeration.DeviceInformationCollection])
if ($devs.Count -eq 0) { throw "no portable storage device (MTP) found" }
$root = [Windows.Devices.Portable.StorageDevice]::FromId($devs[0].Id)

$segs = $Path.Trim('/') -split '/'
$fileName = $segs[-1]
$folderSegs = @()
if ($segs.Count -gt 1) { $folderSegs = $segs[0..($segs.Count - 2)] }

$folder = $root
foreach ($seg in $folderSegs) {
    $folder = Await ($folder.GetFolderAsync($seg)) ([Windows.Storage.StorageFolder])
}

Write-Output ("target folder: {0}" -f $folder.Name)
$file = Await ($folder.GetFileAsync($fileName)) ([Windows.Storage.StorageFile])
Write-Output ("found: {0}" -f $file.Name)

$done = $false
try {
    AwaitAction ($file.RenameAsync($NewName, [Windows.Storage.NameCollisionOption]::FailIfExists))
    Write-Output ("OK  RenameAsync -> {0}" -f $NewName)
    $done = $true
} catch {
    Write-Output ("RenameAsync failed: {0}" -f $_.Exception.Message)
}

if (-not $done) {
    try {
        Await ($file.MoveAsync($folder, $NewName, [Windows.Storage.NameCollisionOption]::FailIfExists)) `
              ([Windows.Storage.StorageFile]) | Out-Null
        Write-Output ("OK  MoveAsync   -> {0}" -f $NewName)
        $done = $true
    } catch {
        Write-Output ("MoveAsync failed: {0}" -f $_.Exception.Message)
    }
}

if (-not $done) { Write-Output "FAIL nothing changed"; exit 1 }

# verify
$files = Await ($folder.GetFilesAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Storage.StorageFile]])
foreach ($f in $files) {
    if ($f.Name -eq $fileName -or $f.Name -eq $NewName) { Write-Output ("verify: {0}" -f $f.Name) }
}
