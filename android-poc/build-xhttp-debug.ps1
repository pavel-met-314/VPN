param(
    [Parameter(Mandatory = $true)][string]$XrayArchive,
    [string]$JavaHome = 'C:\Program Files\Java\jdk-17',
    [string]$AndroidSdk = (Join-Path $env:LOCALAPPDATA 'Android\Sdk')
)

$ErrorActionPreference = 'Stop'
$archive = (Resolve-Path -LiteralPath $XrayArchive).Path
$expected = 'edcefc25b9b3195b11e18624c8269a969d6aabc39c6298a9a5ab29de15d46f3b'
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {
    throw 'Expected the official Xray v26.11.9 Android arm64 archive'
}
$work = Join-Path $env:LOCALAPPDATA ('FamilyVPN-BuildTools\xhttp-debug-' + [guid]::NewGuid().ToString('N'))
$abi = New-Item -ItemType Directory -Path (Join-Path $work 'jni\arm64-v8a')
$zip = [IO.Compression.ZipFile]::OpenRead($archive)
try {
    foreach ($entryName in @('xray', 'LICENSE')) {
        $entries = @($zip.Entries | Where-Object FullName -eq $entryName)
        if ($entries.Count -ne 1) { throw "Missing or duplicate archive entry $entryName" }
        $target = if ($entryName -eq 'xray') { Join-Path $abi.FullName 'libfamilyxray.so' }
            else { Join-Path $work 'XRAY-LICENSE' }
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entries[0], $target)
    }
} finally {
    $zip.Dispose()
}
$previousJava = $env:JAVA_HOME
$previousSdk = $env:ANDROID_HOME
try {
    $env:JAVA_HOME = $JavaHome
    $env:ANDROID_HOME = $AndroidSdk
    Push-Location $PSScriptRoot
    try {
        $tasks = @(':app:assembleDebug', ':app:assembleDebugAndroidTest', ':app:testDebugUnitTest',
            "-PpilotXrayJni=$(Join-Path $work 'jni')", '--console=plain')
        & .\gradlew.bat @tasks
        if ($LASTEXITCODE -ne 0) { throw 'XHTTP debug build failed' }
        Copy-Item -LiteralPath '.\app\build\outputs\apk\debug\app-debug.apk' -Destination $work
        Copy-Item -LiteralPath '.\app\build\outputs\apk\androidTest\debug\app-debug-androidTest.apk' -Destination $work
    } finally { Pop-Location }
} finally {
    $env:JAVA_HOME = $previousJava
    $env:ANDROID_HOME = $previousSdk
}
Get-FileHash -LiteralPath (Join-Path $work 'app-debug.apk') | Select-Object Hash
Write-Output "XHTTP_DEBUG_OUTPUT=$work"
