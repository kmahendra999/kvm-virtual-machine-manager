# Makes the portal come back by itself on this Windows machine: after a restart (once you sign in), and when
# Docker Desktop has been closed or has crashed, and keeps the fixed workers.dev address pointing at the portal. Run once, as yourself (no administrator needed):
#   powershell -ExecutionPolicy Bypass -File scripts\Install-AutoStart.ps1
# Remove again:
#   Unregister-ScheduledTask -TaskName 'KVM Portal autostart' -Confirm:$false
$script = Join-Path $PSScriptRoot 'Start-Portal.ps1'
# conhost --headless runs the check without a window popping up every 2 minutes.
$action = New-ScheduledTaskAction -Execute 'conhost.exe' `
    -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$script`""
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 2)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName 'KVM Portal autostart' -Action $action -Trigger @($atLogon, $repeat) -Settings $settings `
    -Description 'Starts Docker Desktop and the KVM portal when they are not running' -Force | Out-Null
"Installed. The check runs at sign-in and every 2 minutes; its log is $env:LOCALAPPDATA\kvm-portal-autostart.log"
