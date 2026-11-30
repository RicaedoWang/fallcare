# fix_firewall_8787.ps1 -- let the phone reach the FallCare API on port 8787
#
# WHY: Windows blocks inbound connections that match no allow rule. Python was
# previously given an explicit BLOCK rule by a "cancel" click on the firewall
# popup, and an explicit block always outranks an explicit allow. That is why
# adding an allow rule alone did nothing in the last round.
#
# WHAT THIS DOES:
#   1. removes every inbound BLOCK rule that points at the fallcare python.exe
#   2. adds one inbound ALLOW rule for TCP 8787 on the Private profile
#   3. prints the rules back so you can eyeball the result
#
# HOW TO RUN: right click -> "Run with PowerShell" will NOT elevate.
# Use an elevated shell instead:
#   Start-Process powershell -Verb RunAs -ArgumentList '-ExecutionPolicy','Bypass','-File','<this file>'
#
# ASCII only on purpose: Windows PowerShell 5.1 reads .ps1 as GBK.

$ErrorActionPreference = "Stop"

$py = "D:\anaconda\envs\fallcare\python.exe"

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$pr = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "[FATAL] not elevated. Right-click PowerShell -> Run as administrator, then re-run." -ForegroundColor Red
    exit 1
}

Write-Host "[1/3] scanning inbound BLOCK rules for $py ..." -ForegroundColor Cyan
$killed = 0
Get-NetFirewallRule -Direction Inbound -Action Block -ErrorAction SilentlyContinue | ForEach-Object {
    $rule = $_
    $app = $rule | Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue
    if ($app -and $app.Program -and ($app.Program -ieq $py)) {
        Write-Host ("      removing: " + $rule.DisplayName + "  [" + $rule.Name + "]") -ForegroundColor Yellow
        Remove-NetFirewallRule -Name $rule.Name -Confirm:$false
        $killed++
    }
}
if ($killed -eq 0) { Write-Host "      none found (good)" -ForegroundColor Green }

Write-Host "[2/3] adding inbound ALLOW for TCP 8787 (Private) ..." -ForegroundColor Cyan
$existing = Get-NetFirewallRule -DisplayName "FallCare API 8787" -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "      rule already exists, refreshing it" -ForegroundColor DarkGray
    Remove-NetFirewallRule -DisplayName "FallCare API 8787" -Confirm:$false
}
New-NetFirewallRule -DisplayName "FallCare API 8787" `
    -Direction Inbound -Protocol TCP -LocalPort 8787 `
    -Action Allow -Profile Private | Out-Null
Write-Host "      added" -ForegroundColor Green

Write-Host "[3/3] current state:" -ForegroundColor Cyan
Get-NetFirewallPortFilter -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -eq 8787 } | ForEach-Object {
    $r = $_ | Get-NetFirewallRule
    Write-Host ("      " + $r.DisplayName + "  action=" + $r.Action + "  profile=" + $r.Profile + "  enabled=" + $r.Enabled)
}

Write-Host ""
Write-Host "done. from the phone, open in a browser:  http://192.168.86.2:8787/api/health" -ForegroundColor White
Write-Host "if that returns JSON, the mini program will work too." -ForegroundColor White
