$ErrorActionPreference = 'Stop'
# Let the communicator acknowledge the scheduled task before removing access.
Start-Sleep -Seconds 10

# The serial log remains available after temporary build access is removed.
function Write-FinalizerLog([string]$Message) {
    $port = New-Object System.IO.Ports.SerialPort -ArgumentList 'COM1', 115200, 'None', 8, 'One'
    try {
        $port.Open()
        $port.WriteLine("IMAGE_FACTORY_FINALIZE $Message")
    } catch {
        Write-EventLog -LogName Application -Source 'Windows PowerShell' -EventId 1000 `
            -EntryType Warning -Message $Message -ErrorAction SilentlyContinue
    } finally {
        $port.Dispose()
    }
}

try {
    Write-FinalizerLog 'Rotating temporary account credentials'
    $random = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($random) } finally { $rng.Dispose() }
    $password = 'Aa1!' + [Convert]::ToBase64String($random)
    $legacy = -not (Get-Command Set-LocalUser -ErrorAction SilentlyContinue)
    if ($legacy) {
        $accounts = @(Get-CimInstance Win32_UserAccount -Filter "LocalAccount=True AND SID LIKE '%-500'")
        if ($accounts.Count -ne 1) { throw 'Could not identify the built-in Administrator account' }
        $admin = $accounts[0]
        $account = [ADSI]"WinNT://$env:COMPUTERNAME/$($admin.Name),user"
        $account.Invoke('SetPassword', $password) | Out-Null
    } else {
        $admin = Get-LocalUser | Where-Object { $_.SID.Value -match '-500$' }
        Set-LocalUser -SID $admin.SID -Password (ConvertTo-SecureString $password -AsPlainText -Force)
    }

    Write-FinalizerLog 'Removing temporary WinRM and autologon settings'
    $winlogon = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
    Set-ItemProperty $winlogon AutoAdminLogon '0'
    Remove-ItemProperty $winlogon -Name DefaultPassword, AutoLogonCount -ErrorAction SilentlyContinue
    Get-ChildItem WSMan:\localhost\Listener | Remove-Item -Recurse -Force
    & netsh.exe advfirewall firewall delete rule name='ImageFactoryWinRM' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to remove WinRM HTTPS firewall rule' }
    Stop-Service WinRM -Force
    Set-Service WinRM -StartupType Disabled
    Get-ChildItem Cert:\LocalMachine\My | Where-Object FriendlyName -EQ 'Temporary Image Factory WinRM' |
        ForEach-Object { Remove-Item -Path "Cert:\LocalMachine\My\$($_.Thumbprint)" -DeleteKey }

    Write-FinalizerLog 'Removing cached answers and configuring first boot'
    foreach ($name in @('Panther\Unattend.xml', 'Panther\Autounattend.xml',
                        'Panther\Unattend\Unattend.xml', 'Panther\Unattend\Autounattend.xml',
                        'System32\Sysprep\Unattend.xml', 'System32\Sysprep\Autounattend.xml')) {
        $file = Join-Path $env:windir $name
        if (Test-Path $file) { Remove-Item $file -Force }
    }
    $setupScripts = Join-Path $env:windir 'Setup\Scripts'
    if (Test-Path "$setupScripts\Unattend.xml") { Remove-Item "$setupScripts\Unattend.xml" -Force }

    # Remove build-time caches and logs before generalization. Keep cleanup
    # best-effort: some files may be held open by Windows services.
    Write-FinalizerLog 'Cleaning Windows temporary files and update download cache'
    $cleanupPaths = @(
        (Join-Path $env:windir 'Temp'),
        (Join-Path $env:windir 'SoftwareDistribution\Download'),
        (Join-Path $env:windir 'Prefetch'),
        (Join-Path $env:APPDATA 'Microsoft\Windows\Recent'),
        (Join-Path $env:windir 'Panther'),
        (Join-Path $env:windir 'System32\Sysprep\Panther')
    )
    foreach ($path in $cleanupPaths) {
        if (Test-Path -LiteralPath $path) {
            Get-ChildItem -LiteralPath $path -Force -ErrorAction SilentlyContinue |
                Where-Object FullName -NE $PSScriptRoot |
                Remove-Item -Force -Recurse -ErrorAction SilentlyContinue
        }
    }

    Unregister-ScheduledTask -TaskName ImageFactoryFinalize -Confirm:$false
    $answer = Join-Path $env:ProgramFiles 'Cloudbase Solutions\Cloudbase-Init\conf\Unattend.xml'
    [xml]$configuration = Get-Content $answer -Raw
    if ($configuration.SelectNodes("//*[local-name()='Password' or local-name()='AdministratorPassword']").Count) {
        throw 'The Sysprep answer file contains credentials'
    }
    # Keep the service disabled until the vendor's specialize command has completed.
    # Otherwise it can reboot Windows while the specialize command is still running.
    $namespaces = New-Object System.Xml.XmlNamespaceManager -ArgumentList (,$configuration.NameTable)
    $namespaces.AddNamespace('u', $configuration.DocumentElement.NamespaceURI)
    $commands = $configuration.SelectNodes(
        "/u:unattend/u:settings[@pass='specialize']/u:component[@name='Microsoft-Windows-Deployment']/u:RunSynchronous/u:RunSynchronousCommand",
        $namespaces
    )
    if ($commands.Count -ne 1 -or $commands[0].Path -notlike '*cloudbase-init-unattend.conf*') {
        throw 'The Sysprep answer file is missing the expected Cloudbase-Init specialize command'
    }
    $startService = $commands[0].CloneNode($true)
    $startService.Order = '2'
    $startService.Description = 'Enable the Cloudbase-Init service after specialize'
    $startService.Path = 'cmd.exe /c "sc.exe config cloudbase-init start= delayed-auto && exit 1 || exit 3"'
    $startService.WillReboot = 'OnRequest'
    $commands[0].ParentNode.AppendChild($startService) | Out-Null
    # Keep the switch argument free of spaces for Sysprep's command-line parser.
    $localAnswer = Join-Path $env:windir 'System32\Sysprep\ImageFactory-Unattend.xml'
    $configuration.Save($localAnswer)
    Remove-Item -LiteralPath $PSScriptRoot -Force -Recurse
    try {
        Optimize-Volume -DriveLetter C -ReTrim -ErrorAction Stop
    } catch {
        Write-FinalizerLog 'Guest storage did not complete retrim'
    }
    if ($legacy) {
        & net.exe user $admin.Name /active:no | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not disable the built-in Administrator account' }
    } else {
        Disable-LocalUser -SID $admin.SID
    }
    Write-FinalizerLog 'Starting Sysprep generalization and shutdown'
    $result = Start-Process "$env:windir\System32\Sysprep\Sysprep.exe" -ArgumentList (
        "/generalize /oobe /shutdown /quiet /unattend:$localAnswer"
    ) -Wait -PassThru
    $sysprepLog = Join-Path $env:windir 'System32\Sysprep\Panther\setuperr.log'
    if (Test-Path $sysprepLog) {
        Get-Content $sysprepLog -Tail 8 | ForEach-Object { Write-FinalizerLog $_ }
    }
    Write-FinalizerLog "Sysprep exited with code $($result.ExitCode)"
    if ($result.ExitCode -ne 0) {
        throw "Sysprep failed with exit code $($result.ExitCode)"
    }
} catch {
    Write-FinalizerLog "Failed at line $($_.InvocationInfo.ScriptLineNumber): $($_.Exception.Message)"
    exit 1
}
