# Elevated PowerShell: install the forwarding script and automatic refresh.
$ErrorActionPreference = 'Stop'
$directory = Join-Path $env:LOCALAPPDATA 'KITAPBU'
New-Item -ItemType Directory -Force -Path $directory | Out-Null
$script = Join-Path $directory 'windows-ssh-forward.ps1'
Copy-Item (Join-Path $PSScriptRoot 'windows-ssh-forward.ps1') $script -Force
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$logon = New-ScheduledTaskTrigger -AtLogOn -User $identity
$refresh = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'KITAPBU-WSL-SSH' -Action $action -Trigger @($logon,$refresh) -Principal $principal -Settings $settings -Description 'Start WSL SSH and refresh TCP 2222 forwarding when the WSL address changes.' -Force | Out-Null
& $script
# A Windows-owned wsl.exe session keeps the distro alive after all terminals close.
# systemd services alone do not guarantee the lifetime of a WSL instance.
$keepAliveAction = New-ScheduledTaskAction -Execute 'wsl.exe' -Argument '-d Ubuntu-24.04 --exec /bin/sleep infinity'
$keepAliveSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName 'KITAPBU-WSL-KeepAlive' -Action $keepAliveAction -Trigger @($logon,$refresh) -Principal $principal -Settings $keepAliveSettings -Description 'Keep a Windows-owned WSL session alive while the Windows user is logged in.' -Force | Out-Null
Start-ScheduledTask -TaskName 'KITAPBU-WSL-KeepAlive'
Write-Output 'Installed KITAPBU-WSL-SSH: on Windows logon and every 5 minutes while logged in.'
Write-Output 'Started KITAPBU-WSL-KeepAlive: WSL lifetime is independent of open terminal windows.'
