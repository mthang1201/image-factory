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
if (-not (Get-NetAdapter | Where-Object InterfaceDescription -Match 'VirtIO')) {
    throw 'VirtIO network adapter was not detected'
}

$service = Get-CimInstance Win32_Service -Filter "Name='cloudbase-init'"
if ($service.StartName -ne 'LocalSystem') {
    throw 'Cloudbase-Init must run as LocalSystem'
}
$config = Join-Path $env:ProgramFiles 'Cloudbase Solutions\Cloudbase-Init\conf\cloudbase-init.conf'
if (-not (Test-Path $config)) { throw 'Cloudbase-Init configuration is missing' }
@'
[DEFAULT]
username=cloudadmin
groups=Administrators
inject_user_password=true
metadata_services=cloudbaseinit.metadata.services.configdrive.ConfigDriveService,cloudbaseinit.metadata.services.httpservice.HttpService
plugins=cloudbaseinit.plugins.common.sethostname.SetHostNamePlugin,cloudbaseinit.plugins.windows.createuser.CreateUserPlugin,cloudbaseinit.plugins.common.setuserpassword.SetUserPasswordPlugin,cloudbaseinit.plugins.common.userdata.UserDataPlugin
allow_reboot=true
stop_service_on_exit=false
'@ | Set-Content $config -Encoding ASCII

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument (
    '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\Windows\Temp\image-factory\finalize.ps1'
)
Register-ScheduledTask -TaskName ImageFactoryFinalize -Action $action -User SYSTEM -RunLevel Highest -Force |
    Out-Null
