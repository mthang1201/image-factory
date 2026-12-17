$ErrorActionPreference = 'Stop'
$root = 'C:\Windows\Temp\image-factory'
$inventory = Get-Content "$root\inventory.json" -Raw | ConvertFrom-Json
foreach ($product in $inventory.PSObject.Properties) {
    $locations = @(
        "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\$($product.Name)",
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\$($product.Name)"
    )
    $installed = Get-ItemProperty -Path $locations -ErrorAction SilentlyContinue
    if ($installed.DisplayVersion -notcontains $product.Value) {
        throw "Installed product version does not match: $($product.Name)"
    }
    Write-Output "IMAGE_FACTORY_PACKAGE $(([guid]$product.Name).ToString()) $($product.Value)"
}
if ((Get-Service qemu-ga).Status -ne 'Running') { throw 'QEMU guest agent is not running' }
$settings = Get-Content "$root\settings.json" -Raw | ConvertFrom-Json
if ($settings.balloon -and (Get-Service BalloonService).Status -ne 'Running') {
    throw 'VirtIO Balloon service is not running'
}
if (-not (Get-NetAdapter | Where-Object InterfaceDescription -Match 'VirtIO')) {
    throw 'VirtIO network adapter was not detected'
}

if ($settings.firmware -eq 'uefi') {
    if ($settings.secure_boot -and -not (Confirm-SecureBootUEFI)) {
        throw 'Secure Boot was requested but is inactive in the build VM'
    }
    # A fresh VM has a new EFI variable store. Give its firmware a standard
    # fallback path to the signed Windows boot manager on the image itself.
    $letter = 'S:'
    & mountvol.exe $letter /S
    if ($LASTEXITCODE -ne 0) { throw 'Could not mount the EFI system partition' }
    try {
        $windowsBoot = "$letter\EFI\Microsoft\Boot\bootmgfw.efi"
        $fallbackDir = "$letter\EFI\Boot"
        New-Item -ItemType Directory -Path $fallbackDir -Force | Out-Null
        Copy-Item -LiteralPath $windowsBoot -Destination "$fallbackDir\bootx64.efi" -Force
    } finally {
        & mountvol.exe $letter /D
        if ($LASTEXITCODE -ne 0) { throw 'Could not dismount the EFI system partition' }
    }
}

$service = Get-CimInstance Win32_Service -Filter "Name='cloudbase-init'"
if ($service.StartName -ne 'LocalSystem') {
    throw 'Cloudbase-Init must run as LocalSystem'
}
$cloudbase = Join-Path $env:ProgramFiles 'Cloudbase Solutions\Cloudbase-Init'
$config = Join-Path $cloudbase 'conf\cloudbase-init.conf'
if (-not (Test-Path $config)) { throw 'Cloudbase-Init configuration is missing' }
$logDir = Join-Path $cloudbase 'log'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$rdp = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
Set-ItemProperty -LiteralPath $rdp -Name fDenyTSConnections -Value 0
Set-ItemProperty -LiteralPath "$rdp\WinStations\RDP-Tcp" -Name UserAuthentication -Value 1
Enable-NetFirewallRule -Name RemoteDesktop-UserMode-In-TCP, RemoteDesktop-UserMode-In-UDP
Start-Service TermService
$options = @("log_dir=$logDir", 'log_file=cloudbase-init.log')
$plugins = @(
    'cloudbaseinit.plugins.common.mtu.MTUPlugin',
    'cloudbaseinit.plugins.windows.ntpclient.NTPClientPlugin',
    'cloudbaseinit.plugins.common.sethostname.SetHostNamePlugin',
    'cloudbaseinit.plugins.windows.createuser.CreateUserPlugin',
    'cloudbaseinit.plugins.common.networkconfig.NetworkConfigPlugin',
    'cloudbaseinit.plugins.windows.extendvolumes.ExtendVolumesPlugin',
    'cloudbaseinit.plugins.common.setuserpassword.SetUserPasswordPlugin',
    'cloudbaseinit.plugins.common.userdata.UserDataPlugin',
    'cloudbaseinit.plugins.common.localscripts.LocalScriptsPlugin'
)
if ($settings.kms_host) {
    $plugins += 'cloudbaseinit.plugins.windows.licensing.WindowsLicensingPlugin'
    $options += @("kms_host=$($settings.kms_host)", 'set_kms_product_key=true', 'activate_windows=true')
}
$python = Join-Path $cloudbase 'Python\python.exe'
$probe = Join-Path $root 'check-cloudbase.py'
@'
import sys
from importlib import import_module

import servicemanager
import win32api

for plugin in sys.argv[1:]:
    module, _, name = plugin.rpartition(".")
    getattr(import_module(module), name)
'@ | Set-Content -LiteralPath $probe -Encoding ASCII
& $python $probe @plugins
if ($LASTEXITCODE -ne 0) {
    throw 'The approved Cloudbase-Init MSI cannot load its runtime or the selected plugins'
}
@'
[DEFAULT]
username=cloudadmin
groups=Administrators
inject_user_password=true
first_logon_behaviour=no
metadata_services=cloudbaseinit.metadata.services.httpservice.HttpService,cloudbaseinit.metadata.services.configdrive.ConfigDriveService
allow_reboot=true
stop_service_on_exit=false
'@ | Set-Content $config -Encoding ASCII
Add-Content -LiteralPath $config -Value (@("plugins=$($plugins -join ',')") + $options) -Encoding ASCII

if ([int]$settings.build_number -ge 9600) {
    & dism.exe /Online /Cleanup-Image /StartComponentCleanup /NoRestart
    if ($LASTEXITCODE -ne 0) {
        throw "Component store cleanup failed with exit code $LASTEXITCODE"
    }
}
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument (
    '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\Windows\Temp\image-factory\finalize.ps1'
)
# Sysprep requires an elevated local administrator session.
$account = "$env:COMPUTERNAME\Administrator"
$deadline = (Get-Date).AddMinutes(2)
do {
    $interactiveUser = (Get-CimInstance Win32_ComputerSystem).UserName
    if ($interactiveUser -eq $account) { break }
    Start-Sleep -Seconds 3
} while ((Get-Date) -lt $deadline)
if ($interactiveUser -ne $account) {
    throw 'The temporary local administrator session did not start after restart'
}
$winlogon = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
$buildPassword = (Get-ItemProperty -LiteralPath $winlogon).DefaultPassword
$diagnostics = foreach ($relative in @('Panther\setuperr.log', 'Panther\setupact.log',
                                      'Logs\DISM\dism.log')) {
    $path = Join-Path $env:SystemRoot $relative
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        "=== $relative ==="
        Get-Content -LiteralPath $path -Tail 120 -ErrorAction SilentlyContinue | ForEach-Object {
            if ($buildPassword) { $_.Replace($buildPassword, '[REDACTED]') } else { $_ }
        }
    }
}
Set-Content -LiteralPath "$root\setup-diagnostics.log" -Value (@('Windows setup and servicing') + $diagnostics) -Encoding UTF8
Set-ItemProperty $winlogon AutoAdminLogon '0'
Remove-ItemProperty $winlogon -Name DefaultPassword, AutoLogonCount -ErrorAction SilentlyContinue
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName ImageFactoryFinalize -Action $action -Principal $principal -Force |
    Out-Null
