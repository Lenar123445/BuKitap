# Run in elevated PowerShell. Re-run automatically on Windows logon.
[CmdletBinding()]
param([string]$Distro = "Ubuntu-24.04", [int]$Port = 2222)
$ErrorActionPreference = "Stop"
$admin = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $admin.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run PowerShell as Administrator."
}
$wslAddress = (& wsl.exe -d $Distro -- hostname -I).Trim().Split(' ', [StringSplitOptions]::RemoveEmptyEntries)[0]
if ($wslAddress -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw "Cannot determine WSL IPv4 address." }
& wsl.exe -d $Distro -u root -- systemctl start ssh
if ($LASTEXITCODE -ne 0) { throw "SSH service did not start." }
Set-Service iphlpsvc -StartupType Automatic
Start-Service iphlpsvc
$existing = (& netsh.exe interface portproxy show v4tov4) -join "`n"
$mapping = '(?m)^0\.0\.0\.0\s+' + $Port + '\s+' + [regex]::Escape($wslAddress) + '\s+' + $Port + '\s*$'
if ($existing -notmatch $mapping) {
    & netsh.exe interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=$Port connectaddress=$wslAddress connectport=$Port
    if ($LASTEXITCODE -ne 0) { throw "Cannot configure port forwarding." }
}
$rule = "KITAPBU-WSL-SSH-$Port"
if (-not (Get-NetFirewallRule -Name $rule -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -Name $rule -DisplayName "KITAPBU WSL SSH (keys only)" -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -Profile Any | Out-Null
}
Write-Output "Windows TCP $Port -> ${wslAddress}:$Port (SSH public-key authentication)."
