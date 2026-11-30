# restore_factory.ps1 -- one-command rollback to the board's factory autostart script.
#
# Factory state : /sdcard/main.py        (CanMV LVGL desktop, 202211 B) -> boots into demo
# Dev state     : /sdcard/main_demo.py   (same bytes, renamed)           -> boots into REPL
#
# Only the FILE NAME is ever touched. Content is never written to the board.
# Transport is MTP, which is INDEPENDENT of the MicroPython REPL, so this
# rollback stays available even while the board is stuck in a busy loop.
#
# Usage (all flags optional):
#   ...\tools\restore_factory.ps1 -DryRun      # report state, change nothing
#   ...\tools\restore_factory.ps1              # rollback to FACTORY (main_demo.py -> main.py)
#   ...\tools\restore_factory.ps1 -ToDev       # back to DEV mode (main.py -> main_demo.py)
#   ...\tools\restore_factory.ps1 -VerifyOnly  # read-only: export + sha256 vs baseline
#
# NOTE: keep this file pure ASCII -- PowerShell 5.1 reads scripts as GBK.

param(
    [switch]$DryRun,
    [switch]$ToDev,
    [switch]$VerifyOnly
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null

# ---- baseline captured 2026-11-11 from the untouched board -----------------
$BASELINE_SIZE = 202211
$BASELINE_SHA = '6f07c109557509a7db788de4ec49bebda9600a5f25784fc6831965bc62b1e9db'

$FAC_NAME = 'main.py'        # factory autostart name
$DEV_NAME = 'main_demo.py'   # current dev name
$SCRIPT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path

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
    if (-not $task.Wait(30000)) { throw "WinRT call timed out" }
    return $task.Result
}

function AwaitAction($op) {
    $task = $asTaskAction.Invoke($null, @($op))
    if (-not $task.Wait(30000)) { throw "WinRT action timed out" }
}

[Windows.Devices.Enumeration.DeviceInformation, Windows.Devices.Enumeration, ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Portable.StorageDevice, Windows.Devices.Portable, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFolder, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.NameCollisionOption, Windows.Storage, ContentType=WindowsRuntime] | Out-Null

function Get-Snapshot() {
    $files = Await ($sdcard.GetFilesAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Storage.StorageFile]])
    $fac = $false
    $dev = $false
    foreach ($f in $files) {
        if ($f.Name -eq $FAC_NAME) { $fac = $true }
        if ($f.Name -eq $DEV_NAME) { $dev = $true }
    }
    return [pscustomobject]@{ Fac = $fac; Dev = $dev }
}

function Check-Hash([string]$name) {
    $tmp = Join-Path $env:TEMP ('board_chk_' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    try {
        & powershell -ExecutionPolicy Bypass -File (Join-Path $SCRIPT_DIR 'wpd_get.ps1') `
              -Paths ("sdcard/" + $name) -Dest $tmp 2>&1 | Out-Null
        $local = Join-Path $tmp $name
        if (-not (Test-Path $local)) {
            Write-Host "  hash   : SKIP (could not export for verification)"
            return $false
        }
        $h = (Get-FileHash -Path $local -Algorithm SHA256).Hash.ToLower()
        $s = (Get-Item $local).Length
        Write-Host ("  hash   : size={0}  sha256={1}" -f $s, $h)
        if ($s -eq $BASELINE_SIZE -and $h -eq $BASELINE_SHA) {
            Write-Host "  verdict: MATCHES baseline -- factory bytes intact"
            return $true
        }
        Write-Host "  verdict: MISMATCH vs baseline"
        Write-Host ("           expected size={0}  sha256={1}" -f $BASELINE_SIZE, $BASELINE_SHA)
        return $false
    } finally {
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    }
}

# ---- connect --------------------------------------------------------------
$selector = [Windows.Devices.Portable.StorageDevice]::GetDeviceSelector()
$devs = Await ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($selector)) `
              ([Windows.Devices.Enumeration.DeviceInformationCollection])
if ($devs.Count -eq 0) { throw "no MTP device found -- plug the side Type-C in and retry" }
$root = [Windows.Devices.Portable.StorageDevice]::FromId($devs[0].Id)
Write-Output ("device : {0}" -f $devs[0].Name)
$sdcard = Await ($root.GetFolderAsync('sdcard')) ([Windows.Storage.StorageFolder])

# ---- snapshot -------------------------------------------------------------
$snap = Get-Snapshot
Write-Output "state  :"
if ($snap.Fac) { Write-Output ("  FACTORY  {0}  present  -> boots into LVGL desktop" -f $FAC_NAME) } else { Write-Output ("  FACTORY  {0}  absent" -f $FAC_NAME) }
if ($snap.Dev) { Write-Output ("  DEV      {0}  present  -> boots into REPL" -f $DEV_NAME) } else { Write-Output ("  DEV      {0}  absent" -f $DEV_NAME) }

if ($snap.Fac -and $snap.Dev) {
    Write-Output "REFUSE : both files present. Inspect with: tools\wpd_probe.ps1 -Sub sdcard"
    exit 2
}

$current = if ($snap.Fac) { $FAC_NAME } elseif ($snap.Dev) { $DEV_NAME } else { $null }

if (-not $current) {
    Write-Output "ERROR  : neither file present -- board filesystem is not in the expected shape."
    Write-Output "         Restore from local copy: data\board_backup\sdcard_main.py ($BASELINE_SIZE B)"
    exit 3
}

# ---- verify only ----------------------------------------------------------
if ($VerifyOnly) {
    Write-Output ("check  : " + $current)
    if (Check-Hash $current) { exit 0 } else { exit 1 }
}

# ---- decide ---------------------------------------------------------------
$srcName = $null
$dstName = $null
if ($ToDev) {
    if ($snap.Dev) { Write-Output "action : already DEV, nothing to do" }
    else { $srcName = $FAC_NAME; $dstName = $DEV_NAME }
} else {
    if ($snap.Fac) { Write-Output "action : already FACTORY, nothing to do" }
    else { $srcName = $DEV_NAME; $dstName = $FAC_NAME }
}

if ($DryRun) {
    if ($srcName) { Write-Output ("dryrun : would rename {0} -> {1} (nothing changed)" -f $srcName, $dstName) }
    exit 0
}

# ---- rename ---------------------------------------------------------------
if ($srcName) {
    Write-Output ("action : renaming {0} -> {1}" -f $srcName, $dstName)
    $file = Await ($sdcard.GetFileAsync($srcName)) ([Windows.Storage.StorageFile])
    $done = $false
    try {
        AwaitAction ($file.RenameAsync($dstName, [Windows.Storage.NameCollisionOption]::FailIfExists))
        Write-Output ("OK     RenameAsync -> {0}" -f $dstName)
        $done = $true
    } catch {
        Write-Output ("       RenameAsync failed: {0}" -f $_.Exception.Message)
    }
    if (-not $done) {
        try {
            Await ($file.MoveAsync($sdcard, $dstName, [Windows.Storage.NameCollisionOption]::FailIfExists)) `
                  ([Windows.Storage.StorageFile]) | Out-Null
            Write-Output ("OK     MoveAsync   -> {0}" -f $dstName)
            $done = $true
        } catch {
            Write-Output ("       MoveAsync failed: {0}" -f $_.Exception.Message)
        }
    }
    if (-not $done) { Write-Output "FAIL   nothing changed"; exit 1 }

    $snap2 = Get-Snapshot
    Write-Output ("verify : main.py={0}  main_demo.py={1}" -f $snap2.Fac, $snap2.Dev)
    if ($ToDev) {
        if (-not $snap2.Dev) { Write-Output "FAIL   dev name not visible after rename"; exit 1 }
        $current = $DEV_NAME
    } else {
        if (-not $snap2.Fac) { Write-Output "FAIL   factory name not visible after rename"; exit 1 }
        $current = $FAC_NAME
    }
}

# ---- integrity ------------------------------------------------------------
Write-Output ("check  : " + $current)
$ok = Check-Hash $current

Write-Output ""
if ($ToDev) {
    Write-Output "DONE -> DEV mode. On next boot the board stops at the REPL (no autostart)."
    Write-Output "  Roll back to factory anytime:  .\tools\restore_factory.ps1"
} else {
    Write-Output "DONE -> FACTORY behaviour restored."
    Write-Output "  Next RESET / power-cycle auto-runs the CanMV LVGL desktop again."
    Write-Output "  Back to dev mode:  .\tools\restore_factory.ps1 -ToDev"
}
if ($ok) { exit 0 } else { exit 1 }
