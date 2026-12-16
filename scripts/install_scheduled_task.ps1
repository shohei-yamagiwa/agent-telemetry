param(
    [string]$TaskName = "AgentTelemetrySync",
    [int]$IntervalMinutes = 10,
    [double]$SinceHours = 6.0
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$syncScript = Join-Path $repoRoot "scripts\sync_background.pyw"
if (-not (Test-Path -LiteralPath $syncScript)) {
    throw "Sync script not found: $syncScript"
}

$pythonwExe = (py -3 -c "import sys, pathlib; p = pathlib.Path(sys.executable).with_name('pythonw.exe'); print(p if p.is_file() else sys.executable)").Trim()
if (-not (Test-Path -LiteralPath $pythonwExe)) {
    throw "pythonw.exe not found: $pythonwExe"
}

$action = New-ScheduledTaskAction `
    -Execute $pythonwExe `
    -Argument "`"$syncScript`" --since-hours $SinceHours" `
    -WorkingDirectory $repoRoot

$trigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 3) `
    -Hidden

$principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "Collects Codex, Claude Code, Antigravity, and wrapper spool telemetry and flushes to Grafana Cloud OTLP." `
    -Force | Out-Null

Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | ConvertTo-Json -Compress
