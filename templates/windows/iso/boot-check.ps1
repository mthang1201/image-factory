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
} catch {
    $result = @{error = $_.Exception.Message}
}
$port = New-Object System.IO.Ports.SerialPort -ArgumentList 'COM1', 115200, 'None', 8, 'One'
try {
    $port.Open()
    $port.WriteLine("IMAGE_FACTORY_READY $nonce $($result | ConvertTo-Json -Compress)")
} finally {
    $port.Dispose()
}
