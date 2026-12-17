#ps1_sysnative
$ErrorActionPreference = 'Stop'
$nonce = '@NONCE@'
# Retain the result in the disposable clone even if the UART is not ready yet.
$reportPath = Join-Path $env:TEMP "image-factory-boot-$nonce.log"
Set-Content -LiteralPath $reportPath -Value 'Config-drive verification started' -Encoding ASCII
try {
    $os = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
    if ($os.CurrentBuildNumber -ne '@BUILD@' -or $os.EditionID -ne '@EDITION@') {
        throw 'Unexpected Windows edition or version'
    }
    @UPDATE_CHECK@
    if ($env:COMPUTERNAME -ne ('factory-' + $nonce.Substring(0, 7))) {
        throw 'Config-drive hostname was not applied'
    }
    $accounts = @(Get-CimInstance Win32_UserAccount -Filter "LocalAccount=True AND SID LIKE '%-500'")
    if ($accounts.Count -ne 1) { throw 'Could not identify the built-in Administrator account' }
    $admin = $accounts[0]
    $winlogon = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
    $winrm = Get-CimInstance Win32_Service -Filter "Name='WinRM'"
    $remaining = @(
        if (-not $admin.Disabled) { 'built-in Administrator is enabled' }
        if ($winlogon.AutoAdminLogon -eq '1' -or $winlogon.DefaultPassword) { 'autologon is configured' }
        if (-not $winrm -or $winrm.State -ne 'Stopped' -or $winrm.StartMode -ne 'Disabled') { 'WinRM is enabled' }
        if (Get-ScheduledTask -TaskName ImageFactoryFinalize -ErrorAction SilentlyContinue) { 'finalizer task exists' }
        if (Get-ChildItem Cert:\LocalMachine\My | Where-Object FriendlyName -EQ 'Temporary Image Factory WinRM') {
            'temporary WinRM certificate exists'
        }
    )
    if ($remaining.Count) {
        throw ('Temporary build access survived generalization: ' + ($remaining -join ', '))
    }
    if ((Get-Service qemu-ga).Status -ne 'Running') {
        throw 'QEMU guest agent is not running'
    }
    if (@GUEST_CHECKS@) {
        $systemPartition = Get-Partition -DriveLetter C
        $systemDisk = Get-Disk -Number $systemPartition.DiskNumber
        if ($systemDisk.PartitionStyle -ne '@PARTITION_STYLE@') {
            throw 'The system disk has the wrong firmware partition layout'
        }
        if (@SECURE_BOOT@ -and -not (Confirm-SecureBootUEFI)) {
            throw 'Secure Boot was requested but is inactive'
        }
        $pci = @(Get-CimInstance Win32_PnPEntity | Where-Object PNPDeviceID -Like 'PCI\*')
        $missing = @($pci | Where-Object ConfigManagerErrorCode -EQ 28)
        if ($missing.Count) {
            throw ('PCI devices are missing drivers: ' + ($missing.PNPDeviceID -join ', '))
        }
        $virtio = @($pci | Where-Object PNPDeviceID -Like 'PCI\VEN_1AF4*')
        if ($virtio | Where-Object ConfigManagerErrorCode -NE 0) {
            throw 'A VirtIO PCI device has a PnP error'
        }
        foreach ($name in @('@STORAGE_DRIVER@', 'netkvm', 'VirtioSerial')) {
            $driver = Get-CimInstance Win32_SystemDriver -Filter "Name='$name'"
            if ($driver.State -ne 'Running' -or $virtio.Service -notcontains $name) {
                throw "VirtIO driver is not running on its device: $name"
            }
        }
        $adapter = Get-NetAdapter | Where-Object InterfaceDescription -Match 'VirtIO' |
            Where-Object Status -EQ 'Up'
        if (-not $adapter) { throw 'VirtIO network adapter is not up' }
        $rdp = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
        $rdpService = Get-CimInstance Win32_Service -Filter "Name='TermService'"
        $rdpListener = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp'
        $rdpFirewall = Get-NetFirewallRule -PolicyStore ActiveStore -Name RemoteDesktop-UserMode-In-TCP
        $profiles = @(Get-NetConnectionProfile -InterfaceIndex $adapter.ifIndex)
        $rdpProfiles = @(([string]$rdpFirewall.Profile) -split ',\s*')
        $permittedProfile = $profiles | Where-Object {
            $category = ([string]$_.NetworkCategory).Replace('DomainAuthenticated', 'Domain')
            $rdpProfiles -contains 'Any' -or $rdpProfiles -contains $category
        }
        if ($rdp.fDenyTSConnections -ne 0 -or $rdpListener.UserAuthentication -ne 1 -or
            $rdpService.State -ne 'Running' -or $rdpFirewall.Enabled -ne 'True' -or
            $rdpFirewall.Action -ne 'Allow' -or $rdpFirewall.Direction -ne 'Inbound' -or
            -not $permittedProfile -or
            -not (Get-NetTCPConnection -State Listen -LocalPort 3389 -ErrorAction SilentlyContinue)) {
            throw 'Remote Desktop is not configured'
        }
        if ($systemPartition.Size -lt @MIN_SYSTEM_BYTES@) {
            throw "The C: partition did not expand to the requested virtual disk size"
        }
        $cloudUser = Get-CimInstance Win32_UserAccount -Filter "LocalAccount=True AND Name='cloudadmin'"
        $admins = Get-CimInstance Win32_Group -Filter "LocalAccount=True AND SID='S-1-5-32-544'"
        $members = Get-CimAssociatedInstance -InputObject $admins -Association Win32_GroupUser
        if (-not $cloudUser -or $cloudUser.Disabled -or $members.SID -notcontains $cloudUser.SID) {
            throw 'Cloudbase-Init account is missing or not an administrator'
        }
        Add-Type -Namespace ImageFactory -Name Logon -MemberDefinition @'
[DllImport("advapi32.dll", EntryPoint="LogonUserW", CharSet=CharSet.Unicode, ExactSpelling=true, SetLastError=true)]
public static extern bool Check(string user, string domain, string password, int logonType, int provider, out IntPtr token);
[DllImport("kernel32.dll")]
public static extern bool CloseHandle(IntPtr token);
'@
        $token = [IntPtr]::Zero
        if (-not [ImageFactory.Logon]::Check('cloudadmin', '.', '@CLOUD_PASSWORD@', 2, 0, [ref]$token)) {
            throw 'Windows rejected the metadata password for cloudadmin'
        }
        [void][ImageFactory.Logon]::CloseHandle($token)
    }
    if (@BALLOON@) {
        $balloonDriver = Get-CimInstance Win32_SystemDriver -Filter "Name='BALLOON'"
        if ($balloonDriver.State -ne 'Running' -or (Get-Service BalloonService).Status -ne 'Running') {
            throw 'VirtIO Balloon driver and service must both be running'
        }
    }
    $inventory = '@EXPECTED@' | ConvertFrom-Json
    foreach ($product in $inventory.PSObject.Properties) {
        $code = '{' + $product.Name + '}'
        $locations = @(
            "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\$code",
            "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\$code"
        )
        $installed = Get-ItemProperty -Path $locations -ErrorAction SilentlyContinue
        if ($installed.DisplayVersion -notcontains $product.Value) {
            throw "Installed product version does not match: $code"
        }
    }
    $adminSid = New-Object System.Security.Principal.SecurityIdentifier -ArgumentList $admin.SID
    $result = @{hostname = $env:COMPUTERNAME; machine_sid = $adminSid.AccountDomainSid.Value}
    if (@GUEST_CHECKS@) { $result.system_partition_bytes = $systemPartition.Size }
} catch {
    $result = @{error = $_.Exception.Message}
}
$message = "IMAGE_FACTORY_READY $nonce $($result | ConvertTo-Json -Compress)"
Set-Content -LiteralPath $reportPath -Value $message -Encoding ASCII
$deadline = (Get-Date).AddMinutes(5)
do {
    $port = New-Object System.IO.Ports.SerialPort -ArgumentList 'COM1', 115200, 'None', 8, 'One'
    try {
        $port.WriteTimeout = 5000
        $port.Open()
        $port.WriteLine($message)
        return
    } catch [System.Exception] {
        Add-Content -LiteralPath $reportPath -Value $_.Exception.Message -Encoding ASCII
    } finally {
        $port.Dispose()
    }
    Start-Sleep -Seconds 5
} while ((Get-Date) -lt $deadline)
throw 'Unable to send the config-drive verification result over COM1'
