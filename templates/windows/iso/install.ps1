$ErrorActionPreference = 'Stop'
$root = 'C:\Windows\Temp\image-factory'
$media = @(Get-Volume -FileSystemLabel IFSEED)
if ($media.Count -ne 1 -or -not $media[0].DriveLetter) {
    throw 'The approved provisioning CD is not mounted'
}
New-Item -ItemType Directory -Path $root -Force | Out-Null
$mediaRoot = $media[0].DriveLetter + ':\'
$payload = Join-Path $mediaRoot 'payload\*'
Copy-Item -Path $payload -Destination $root

$os = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
$settings = Get-Content "$root\settings.json" -Raw | ConvertFrom-Json
if ($os.CurrentBuildNumber -ne $settings.build_number -or $os.EditionID -ne $settings.edition -or
    $os.InstallationType -ne 'Server') {
    throw 'Installation media must match the selected Windows Server build and Desktop Experience edition.'
}

if ($settings.balloon) {
    $balloonDir = Join-Path $env:ProgramFiles 'VirtIO Balloon'
    New-Item -ItemType Directory -Path $balloonDir -Force | Out-Null
    $balloon = Join-Path $balloonDir 'blnsvr.exe'
    Copy-Item -LiteralPath (Join-Path $mediaRoot 'drivers\balloon\blnsvr.exe') -Destination $balloon
    $result = Start-Process -FilePath $balloon -ArgumentList '-i' -Wait -PassThru
    if ($result.ExitCode -ne 0 -or -not (Get-Service BalloonService -ErrorAction SilentlyContinue)) {
        throw 'VirtIO Balloon service installation failed'
    }
}

$inventory = [ordered]@{}
$installer = New-Object -ComObject WindowsInstaller.Installer
foreach ($msi in Get-ChildItem "$root\*.msi" | Sort-Object Name) {
    $database = $installer.OpenDatabase($msi.FullName, 0)
    $identity = @{}
    foreach ($property in @('ProductCode', 'ProductVersion')) {
        $query = 'SELECT `Value` FROM `Property` WHERE `Property` = ''{0}''' -f $property
        $view = $database.OpenView($query)
        $view.Execute()
        $record = $view.Fetch()
        if (-not $record) { throw "MSI is missing $property" }
        $identity[$property] = $record.StringData(1)
        $view.Close()
    }
    if ($inventory.Contains($identity.ProductCode)) { throw 'Duplicate MSI product code' }
    $inventory[$identity.ProductCode] = $identity.ProductVersion
    $msiArguments = '/i "' + $msi.FullName + '" /qn /norestart ALLUSERS=1 REBOOT=ReallySuppress'
    if ($msi.Name -eq '02-cloudbase.msi') { $msiArguments += ' RUN_SERVICE_AS_LOCAL_SYSTEM=1' }
    $result = Start-Process msiexec.exe -ArgumentList $msiArguments -Wait -PassThru
    if ($result.ExitCode -notin @(0, 3010)) {
        throw "MSI installation failed for $($msi.Name) with exit code $($result.ExitCode)"
    }
}
$inventory | ConvertTo-Json | Set-Content "$root\inventory.json" -Encoding ASCII
# The image service starts after generalization. Avoid running it on the build instance.
Stop-Service cloudbase-init -ErrorAction SilentlyContinue
Set-Service cloudbase-init -StartupType Disabled
