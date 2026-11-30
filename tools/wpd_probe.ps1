# wpd_probe.ps1 -- read-only enumeration of the CanMV board (MTP/WPD) file tree.
# No writes, no deletes, no renames: only GetFilesAsync / GetFoldersAsync / BasicProperties.
param(
    [int]$Depth = 3,
    [string]$Only = "",
    [string]$Sub = ""
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($op, [Type]$resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    if (-not $task.Wait(15000)) { throw "WinRT call timed out" }
    return $task.Result
}

[Windows.Devices.Enumeration.DeviceInformation, Windows.Devices.Enumeration, ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Portable.StorageDevice, Windows.Devices.Portable, ContentType=WindowsRuntime] | Out-Null

$selector = [Windows.Devices.Portable.StorageDevice]::GetDeviceSelector()
$devs = Await ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($selector)) `
              ([Windows.Devices.Enumeration.DeviceInformationCollection])

Write-Output ("portable storage devices found: {0}" -f $devs.Count)
foreach ($d in $devs) {
    Write-Output ("  DEV  {0}  |  {1}" -f $d.Name, $d.Id)
}

if ($devs.Count -eq 0) {
    Write-Output "none: this MTP interface is not exposed as a Storage device"
    return
}

function Show-Tree($folder, [string]$prefix, [int]$level, [int]$maxDepth) {
    if ($level -gt $maxDepth) { return }

    $folders = Await ($folder.GetFoldersAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Storage.StorageFolder]])
    $files   = Await ($folder.GetFilesAsync())   ([System.Collections.Generic.IReadOnlyList[Windows.Storage.StorageFile]])

    foreach ($f in $folders) {
        if ($Only -and ($f.Name -notmatch $Only)) { continue }
        Write-Output ("{0}[D] {1}/" -f $prefix, $f.Name)
        Show-Tree $f ($prefix + "    ") ($level + 1) $maxDepth
    }
    foreach ($f in $files) {
        $size = "?"
        try {
            $bp = Await ($f.GetBasicPropertiesAsync()) ([Windows.Storage.FileProperties.BasicProperties])
            $size = ("{0:N0}" -f $bp.Size)
        } catch { }
        Write-Output ("{0}[F] {1,-38} {2} B" -f $prefix, $f.Name, $size)
    }
}

$root = [Windows.Devices.Portable.StorageDevice]::FromId($devs[0].Id)
if ($null -eq $root) { Write-Output "FromId returned null"; return }

# 可选：先导航到子目录再展开
if ($Sub) {
    foreach ($seg in ($Sub.Trim('/') -split '/')) {
        try {
            $root = Await ($root.GetFolderAsync($seg)) ([Windows.Storage.StorageFolder])
        } catch {
            Write-Output ("path not found: {0} (at {1})" -f $Sub, $seg); return
        }
    }
}

Write-Output ""
Write-Output ("root: {0}  (name={1})" -f $root.DisplayName, $root.Name)
Write-Output ("-" * 72)
Show-Tree $root "" 1 $Depth
