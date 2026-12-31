$ErrorActionPreference = 'Stop'

function Write-BootstrapLog([string]$Message) {
    $port = New-Object System.IO.Ports.SerialPort -ArgumentList 'COM1', 115200, 'None', 8, 'One'
    try {
        $port.WriteTimeout = 3000
        $port.Open()
        $port.WriteLine("IMAGE_FACTORY_BOOTSTRAP $Message")
    } catch {
        Write-Output $Message
    } finally {
        $port.Dispose()
    }
}

trap {
    Write-BootstrapLog "Failed at line $($_.InvocationInfo.ScriptLineNumber): $($_.Exception.Message)"
    break
}

Write-BootstrapLog 'First logon started'
$settings = Get-Content "$PSScriptRoot\payload\settings.json" -Raw | ConvertFrom-Json
$legacy = $settings.build_number -in @('9200', '9600')
$drivers = @('network', 'serial')
if ($settings.balloon) { $drivers += 'balloon' }
foreach ($driver in $drivers) {
    Write-BootstrapLog "Installing VirtIO $driver"
    if ($legacy) {
        foreach ($inf in Get-ChildItem "$PSScriptRoot\drivers\$driver\*.inf") {
            & pnputil.exe -i -a $inf.FullName
            if ($LASTEXITCODE -notin @(0, 3010)) {
                throw "VirtIO driver installation failed: $($inf.Name)"
            }
        }
    } else {
        & pnputil.exe /add-driver "$PSScriptRoot\drivers\$driver\*.inf" /install
        if ($LASTEXITCODE -notin @(0, 3010)) {
            throw "VirtIO driver installation failed: $driver"
        }
    }
}

Write-BootstrapLog 'Starting temporary WinRM HTTPS listener'
Write-BootstrapLog 'Setting WinRM service startup to Automatic'
Set-Service WinRM -StartupType Automatic
Write-BootstrapLog 'Starting WinRM service'
Start-Service WinRM
Write-BootstrapLog 'Creating temporary WinRM certificate'
if ($legacy) {
    # The legacy PKI module does not consistently provide New-SelfSignedCertificate.
    $request = Join-Path $env:TEMP 'image-factory-winrm.inf'
    $response = Join-Path $env:TEMP 'image-factory-winrm.cer'
    try {
        @'
[Version]
Signature="$Windows NT$"
[NewRequest]
Subject="CN=image-factory"
RequestType=Cert
MachineKeySet=TRUE
KeyLength=2048
HashAlgorithm=sha256
ProviderName="Microsoft RSA SChannel Cryptographic Provider"
KeySpec=1
KeyUsage=0xa0
[EnhancedKeyUsageExtension]
OID=1.3.6.1.5.5.7.3.1
'@ | Set-Content -LiteralPath $request -Encoding ASCII
        & certreq.exe -new -machine -q $request $response
        if ($LASTEXITCODE -ne 0) { throw 'Temporary WinRM certificate creation failed' }
        $issued = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 -ArgumentList $response
        $cert = Get-Item "Cert:\LocalMachine\My\$($issued.Thumbprint)" -ErrorAction SilentlyContinue
        if (-not $cert -or -not $cert.HasPrivateKey) {
            & certreq.exe -accept -machine -q $response
            if ($LASTEXITCODE -ne 0) { throw 'Temporary WinRM certificate installation failed' }
            $cert = Get-Item "Cert:\LocalMachine\My\$($issued.Thumbprint)"
        }
        if (-not $cert.HasPrivateKey) { throw 'Temporary WinRM certificate has no private key' }
    } finally {
        Remove-Item -LiteralPath $request, $response -ErrorAction SilentlyContinue
    }
} else {
    $cert = New-SelfSignedCertificate -DnsName 'image-factory' -CertStoreLocation Cert:\LocalMachine\My
}
$cert.FriendlyName = 'Temporary Image Factory WinRM'
Write-BootstrapLog 'Registering WinRM HTTPS listener'
New-Item WSMan:\localhost\Listener -Transport HTTPS -Address '*' -CertificateThumbprint $cert.Thumbprint -Force |
    Out-Null
Write-BootstrapLog 'Applying WinRM authentication and transport settings'
Set-Item WSMan:\localhost\Service\Auth\Basic -Value $false
Set-Item WSMan:\localhost\Service\AllowUnencrypted -Value $false
Write-BootstrapLog 'Adding WinRM HTTPS firewall rule'
& netsh.exe advfirewall firewall add rule name='ImageFactoryWinRM' dir=in action=allow protocol=TCP localport=5986 | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Failed to add WinRM HTTPS firewall rule' }
Write-BootstrapLog 'Temporary WinRM HTTPS listener is ready'
