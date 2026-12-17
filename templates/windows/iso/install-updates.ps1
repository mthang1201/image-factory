$ErrorActionPreference = 'Stop'
$media = @(Get-Volume -FileSystemLabel IFSEED)
if ($media.Count -ne 1 -or -not $media[0].DriveLetter) {
    throw 'The approved provisioning CD is not mounted'
}
$mediaRoot = $media[0].DriveLetter + ':\'
$settings = Get-Content (Join-Path $mediaRoot 'payload\settings.json') -Raw | ConvertFrom-Json
$kind = $env:IF_UPDATE_KIND
if (-not $settings.updates -or $kind -notin @('os', 'dotnet')) {
    throw 'Missing pinned Windows servicing configuration'
}
$packageName = "$kind.msu"

# DISM discovers the checkpoint MSUs alongside the named target OS MSU.
$staged = Join-Path $env:SystemRoot "Temp\image-factory-updates-$kind"
New-Item -ItemType Directory -Path $staged -ErrorAction Stop | Out-Null
try {
    Copy-Item -Path (Join-Path $mediaRoot "updates\$kind\*.msu") -Destination $staged
    $package = Join-Path $staged $packageName
    if (-not (Test-Path -LiteralPath $package -PathType Leaf)) {
        throw "Pinned Windows update is absent: $packageName"
    }
    & dism.exe /Online /Add-Package "/PackagePath:$package" /NoRestart
    if ($LASTEXITCODE -notin @(0, 3010)) {
        throw "DISM servicing failed for $packageName with exit code $LASTEXITCODE"
    }
}
finally {
    Remove-Item -LiteralPath $staged -Recurse -Force
}
