$ErrorActionPreference = 'Stop'
# Let the communicator acknowledge the scheduled task before removing access.
Start-Sleep -Seconds 10

$admin = Get-LocalUser | Where-Object { $_.SID.Value -match '-500$' }
$random = New-Object byte[] 32
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
try { $rng.GetBytes($random) } finally { $rng.Dispose() }
$password = ConvertTo-SecureString ('Aa1!' + [Convert]::ToBase64String($random)) -AsPlainText -Force
Set-LocalUser -SID $admin.SID -Password $password
Disable-LocalUser -SID $admin.SID

$winlogon = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
Set-ItemProperty $winlogon AutoAdminLogon '0'
Remove-ItemProperty $winlogon -Name DefaultPassword, AutoLogonCount -ErrorAction SilentlyContinue
Get-ChildItem WSMan:\localhost\Listener | Remove-Item -Recurse -Force
Remove-NetFirewallRule -Name ImageFactoryWinRM
Stop-Service WinRM -Force
Set-Service WinRM -StartupType Disabled
Get-ChildItem Cert:\LocalMachine\My | Where-Object FriendlyName -EQ 'Temporary Image Factory WinRM' |
    Remove-Item -DeleteKey

foreach ($name in @('Panther\Unattend.xml', 'Panther\Autounattend.xml',
                    'Panther\Unattend\Unattend.xml', 'Panther\Unattend\Autounattend.xml',
                    'System32\Sysprep\Unattend.xml', 'System32\Sysprep\Autounattend.xml')) {
    $file = Join-Path $env:windir $name
    if (Test-Path $file) { Remove-Item $file -Force }
}
$setupScripts = Join-Path $env:windir 'Setup\Scripts'
if (Test-Path "$setupScripts\Unattend.xml") { Remove-Item "$setupScripts\Unattend.xml" -Force }

Unregister-ScheduledTask -TaskName ImageFactoryFinalize -Confirm:$false
Set-Service cloudbase-init -StartupType Automatic
New-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Services\cloudbase-init' -Name DelayedAutoStart `
    -Value 1 -PropertyType DWord -Force | Out-Null
$answer = Join-Path $env:ProgramFiles 'Cloudbase Solutions\Cloudbase-Init\conf\Unattend.xml'
[xml]$configuration = Get-Content $answer -Raw
if ($configuration.SelectNodes("//*[local-name()='Password' or local-name()='AdministratorPassword']").Count) {
    throw 'The Sysprep answer file contains credentials'
}
Remove-Item -LiteralPath $PSScriptRoot -Force -Recurse
$result = Start-Process "$env:windir\System32\Sysprep\Sysprep.exe" -ArgumentList (
    '/generalize /oobe /shutdown /quiet /unattend:"' + $answer + '"'
) -Wait -PassThru
if ($result.ExitCode -ne 0) { throw "Sysprep failed with exit code $($result.ExitCode)" }
