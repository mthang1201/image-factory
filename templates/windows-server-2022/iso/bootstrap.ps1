$ErrorActionPreference = 'Stop'

foreach ($driver in @('network', 'serial')) {
    & pnputil.exe /add-driver "$PSScriptRoot\drivers\$driver\*.inf" /install
    if ($LASTEXITCODE -notin @(0, 3010)) {
        throw "VirtIO driver installation failed: $driver"
    }
}

$winlogon = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
Set-ItemProperty $winlogon AutoAdminLogon '0'
Remove-ItemProperty $winlogon -Name DefaultPassword, AutoLogonCount -ErrorAction SilentlyContinue
Set-Service WinRM -StartupType Automatic
Start-Service WinRM
$cert = New-SelfSignedCertificate -DnsName 'image-factory' -CertStoreLocation Cert:\LocalMachine\My
$cert.FriendlyName = 'Temporary Image Factory WinRM'
New-Item WSMan:\localhost\Listener -Transport HTTPS -Address '*' -CertificateThumbprint $cert.Thumbprint -Force |
    Out-Null
Set-Item WSMan:\localhost\Service\Auth\Basic -Value $false
Set-Item WSMan:\localhost\Service\AllowUnencrypted -Value $false
New-NetFirewallRule -Name 'ImageFactoryWinRM' -DisplayName 'Temporary Image Factory WinRM' `
    -Direction Inbound -Protocol TCP -LocalPort 5986 -Action Allow | Out-Null
