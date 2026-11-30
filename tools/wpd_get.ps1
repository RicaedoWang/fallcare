# wpd_get.ps1 -- copy files OFF the CanMV board (MTP) to a local folder.
# Reads only: uses StorageFile.CopyAsync to a local destination folder.
# Never writes to the board.
param(
    [Parameter(Mandatory=$true)][string[]]$Paths,
    [Parameter(Mandatory=$true)][string]$Dest
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($op, [Type]$resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    if (-not $task.Wait(20000)) { throw "WinRT call timed out" }
    return $task.Result
}

[Windows.Devices.Enumeration.DeviceInformation, Windows.Devices.Enumeration, ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Portable.StorageDevice, Windows.Devices.Portable, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFolder, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null

if (-not (Test-Path $Dest)) { New-Item -ItemType Directory -Force -Path $Dest | Out-Null }
$destFolder = Await ([Windows.Storage.StorageFolder]::GetFolderFromPathAsync((Resolve-Path $Dest).Path)) `
                     ([Windows.Storage.StorageFolder])

$selector = [Windows.Devices.Portable.StorageDevice]::GetDeviceSelector()
$devs = Await ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($selector)) `
              ([Windows.Devices.Enumeration.DeviceInformationCollection])
if ($devs.Count -eq 0) { throw "no portable storage device" }
$root = [Windows.Devices.Portable.StorageDevice]::FromId($devs[0].Id)

foreach ($p in $Paths) {
    $segs = $p.Trim('/') -split '/'
    $cur = $root
    $ok = $true
    for ($i = 0; $i -lt $segs.Count - 1; $i++) {
        try {
            $cur = Await ($cur.GetFolderAsync($segs[$i])) ([Windows.Storage.StorageFolder])
        } catch {
            Write-Output ("MISS  {0}  (no folder {1})" -f $p, $segs[$i]); $ok = $false; break
        }
    }
    if (-not $ok) { continue }

    $leaf = $segs[-1]
    try {
        $file = Await ($cur.GetFileAsync($leaf)) ([Windows.Storage.StorageFile])
        $new = Await ($file.CopyAsync($destFolder, $leaf, [Windows.Storage.NameCollisionOption]::ReplaceExisting)) `
                     ([Windows.Storage.StorageFile])
        $local = Join-Path (Resolve-Path $Dest).Path $leaf
        $len = (Get-Item -LiteralPath $local).Length
        Write-Output ("OK    {0,-58} -> {1}  ({2:N0} B)" -f $p, $leaf, $len)
    } catch {
        Write-Output ("FAIL  {0}  : {1}" -f $p, $_.Exception.Message)
    }
}
