#ps1_sysnative
$ErrorActionPreference = 'Stop'
$nonce = '@NONCE@'
try {
    $os = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
    if ($os.CurrentBuildNumber -ne '@BUILD@' -or $os.EditionID -ne '@EDITION@') {
        throw 'Unexpected Windows edition or version'
    }
    if ($env:COMPUTERNAME -ne ('factory-' + $nonce.Substring(0, 7))) {
        throw 'Config-drive hostname was not applied'
    }
    $admin = Get-LocalUser | Where-Object { $_.SID.Value -match '-500$' }
    $winlogon = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
    $winrm = Get-Service WinRM
    $remaining = @(
        if ($admin.Enabled) { 'built-in Administrator is enabled' }
        if ($winlogon.AutoAdminLogon -eq '1' -or $winlogon.DefaultPassword) { 'autologon is configured' }
        if ($winrm.Status -ne 'Stopped' -or $winrm.StartType -ne 'Disabled') { 'WinRM is enabled' }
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
    $result = @{hostname = $env:COMPUTERNAME; machine_sid = $admin.SID.AccountDomainSid.Value}
} catch {
    $result = @{error = $_.Exception.Message}
}
$port = [System.IO.Ports.SerialPort]::new('COM1', 115200, 'None', 8, 'One')
try {
    $port.Open()
    $port.WriteLine("IMAGE_FACTORY_READY $nonce $($result | ConvertTo-Json -Compress)")
} finally {
    $port.Dispose()
}
