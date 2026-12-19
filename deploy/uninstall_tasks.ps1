#Requires -Version 5.1
<#
.SYNOPSIS
    移除 TW-Swing-Bot 的 Windows 工作排程器任務。
#>

$TaskNames = @("TW-Swing-Bot-Server", "TW-Swing-Bot-Daily")
foreach ($Name in $TaskNames) {
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Host "已移除排程任務：$Name" -ForegroundColor Yellow
    } else {
        Write-Host "排程任務不存在，略過：$Name" -ForegroundColor Gray
    }
}
