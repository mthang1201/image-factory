function Assert-ImageFactoryUpdates([int]$Revision, [string]$DotNetPackage) {
    $actual = Get-ItemPropertyValue 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' UBR
    if ($actual -ne $Revision) {
        throw "Expected Windows OS revision $Revision but found $actual"
    }
    $package = Get-WindowsPackage -Online -PackageName $DotNetPackage -ErrorAction Stop
    if ($package.PackageName -ne $DotNetPackage -or $package.PackageState -ne 'Installed') {
        throw "Pinned .NET package is not installed: $DotNetPackage"
    }
}
