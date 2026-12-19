#Requires -Version 5.1
<#
.SYNOPSIS
    註冊 TW-Swing-Bot 的 Windows 工作排程器任務（24hr Bot 伺服器 ＋ 週一至週五 16:40 盤後排程）。
#>

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
}
if (-not (Test-Path $PythonExe)) {
    throw "找不到虛擬環境 Python：$PythonExe，請先確認 .venv 已建立。"
}

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

# 1. 24 小時 Telegram Bot 常駐任務（登入時自動啟動，異常自動重啟）
$BotTaskName = "TW-Swing-Bot-Server"
$BotAction = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "bot_server.py" `
    -WorkingDirectory $ProjectDir
$BotTrigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$BotSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask `
    -TaskName $BotTaskName `
    -Action $BotAction `
    -Trigger $BotTrigger `
    -Settings $BotSettings `
    -Description "TW-Swing-Bot 24hr Telegram 互動機器人（含異常自動重啟）" `
    -Force | Out-Null

# 2. 每日 16:40 盤後排程任務（週一至週五）
$DailyTaskName = "TW-Swing-Bot-Daily"
$DailyAction = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "daily_scheduler.py --now" `
    -WorkingDirectory $ProjectDir
$DailyTrigger = New-ScheduledTaskTrigger `
    -Weekly `
    -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday `
    -At "16:40"
$DailySettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-ScheduledTask `
    -TaskName $DailyTaskName `
    -Action $DailyAction `
    -Trigger $DailyTrigger `
    -Settings $DailySettings `
    -Description "TW-Swing-Bot 週一至週五 16:40 台股盤後運算與雙軌推播" `
    -Force | Out-Null

Write-Host "已成功註冊 Windows 工作排程任務：" -ForegroundColor Green
Write-Host "  1. $BotTaskName（登入自動啟動 bot_server.py）"
Write-Host "  2. $DailyTaskName（週一至週五 16:40 執行 daily_scheduler.py --now）"
Write-Host "日誌將自動輪替儲存於：$ProjectDir\logs\"
