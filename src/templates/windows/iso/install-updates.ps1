$ErrorActionPreference = 'Stop'
$media = @(Get-Volume -FileSystemLabel IFSEED)
if ($media.Count -ne 1 -or -not $media[0].DriveLetter) {
    throw 'The approved provisioning CD is not mounted'
}
$mediaRoot = $media[0].DriveLetter + ':\'
$settings = Get-Content (Join-Path $mediaRoot 'payload\settings.json') -Raw | ConvertFrom-Json
$kind = $env:IF_UPDATE_KIND
$minutes = [int]$env:IF_UPDATE_MINUTES
if (-not $settings.updates -or $kind -notin @('os', 'dotnet') -or $minutes -le 0) {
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
    $dismLog = Join-Path $staged 'dism.log'
    $cbsLog = Join-Path $env:SystemRoot 'Logs\CBS\CBS.log'
    $arguments = @('/Online', '/Add-Package', "/PackagePath:$package", '/NoRestart', '/Quiet',
                   "/LogPath:$dismLog")
    $servicing = Start-Process -FilePath dism.exe -ArgumentList $arguments -NoNewWindow -PassThru
    $elapsed = [Diagnostics.Stopwatch]::StartNew()
    while (-not $servicing.WaitForExit(60000)) {
        if ($elapsed.Elapsed.TotalMinutes -ge $minutes) {
            Stop-Process -InputObject $servicing -Force -ErrorAction SilentlyContinue
            Get-Content -LiteralPath $dismLog, $cbsLog -Tail 20 -ErrorAction SilentlyContinue
            throw "DISM servicing exceeded $minutes minutes for $packageName"
        }
        Write-Output "DISM is still servicing $packageName"
        Get-Content -LiteralPath $cbsLog -Tail 3 -ErrorAction SilentlyContinue
    }
    if ($servicing.ExitCode -notin @(0, 3010)) {
        Get-Content -LiteralPath $dismLog, $cbsLog -Tail 20 -ErrorAction SilentlyContinue
        throw "DISM servicing failed for $packageName with exit code $($servicing.ExitCode)"
    }
    Write-Output "DISM completed servicing $packageName with exit code $($servicing.ExitCode)"
}
finally {
    Remove-Item -LiteralPath $staged -Recurse -Force
}
