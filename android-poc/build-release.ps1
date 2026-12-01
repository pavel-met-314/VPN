param(
    [string]$SigningDirectory = (Join-Path $env:USERPROFILE '.android\family-vpn-signing'),
    [string]$XrayArchive
)

$ErrorActionPreference = 'Stop'
$keyStore = Join-Path $SigningDirectory 'family-vpn-release.p12'
$passwordFile = Join-Path $SigningDirectory 'password.dpapi'
if (-not (Test-Path -LiteralPath $keyStore) -or -not (Test-Path -LiteralPath $passwordFile)) {
    throw 'Permanent Family VPN signing key and DPAPI password file are required.'
}
$sdk = Join-Path $env:LOCALAPPDATA 'Android\Sdk'
$tools = Join-Path $sdk 'build-tools\36.1.0'
$env:ANDROID_HOME = $sdk
$tasks = @(':app:assembleRelease', ':app:lintRelease', ':app:testReleaseUnitTest', '--console=plain')
if ($XrayArchive) {
    $archive = (Resolve-Path -LiteralPath $XrayArchive).Path
    $expected = 'edcefc25b9b3195b11e18624c8269a969d6aabc39c6298a9a5ab29de15d46f3b'
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {
        throw 'Expected the official Xray v26.11.9 Android arm64 archive.'
    }
    $pilotRoot = Join-Path $env:LOCALAPPDATA ('FamilyVPN-BuildTools\xhttp-release-' + [guid]::NewGuid())
    $abi = New-Item -ItemType Directory -Path (Join-Path $pilotRoot 'jni/arm64-v8a')
    $licenses = New-Item -ItemType Directory -Path (Join-Path $pilotRoot 'assets/licenses')
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        foreach ($entryName in @('xray', 'LICENSE')) {
            $entries = @($zip.Entries | Where-Object FullName -eq $entryName)
            if ($entries.Count -ne 1) { throw "Missing or duplicate archive entry $entryName" }
            $target = if ($entryName -eq 'xray') { Join-Path $abi.FullName 'libfamilyxray.so' }
                else { Join-Path $licenses.FullName 'Xray-core-LICENSE' }
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entries[0], $target)
        }
    } finally { $zip.Dispose() }
    @'
Xray-core v26.11.9, distributed as the unmodified upstream Android arm64 binary.
License: Mozilla Public License 2.0. See Xray-core-LICENSE.
Source: https://github.com/XTLS/Xray-core/tree/v26.11.9
Upstream release: https://github.com/XTLS/Xray-core/releases/tag/v26.11.9
'@ | Set-Content -Encoding utf8 (Join-Path $licenses.FullName 'Xray-core-NOTICE.txt')
    $tasks += "-PpilotXrayReleaseDir=$pilotRoot"
}
$password = Get-Content -LiteralPath $passwordFile -Raw | ConvertTo-SecureString
try {
    Push-Location $PSScriptRoot
    try {
        & .\gradlew.bat @tasks
        if ($LASTEXITCODE -ne 0) { throw 'Release build or lint failed.' }
    } finally {
        Pop-Location
    }
    $unsigned = Join-Path $PSScriptRoot 'app\build\outputs\apk\release\app-release-unsigned.apk'
    $badging = @(& (Join-Path $tools 'aapt.exe') dump badging $unsigned)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect APK metadata.' }
    $packageLine = $badging | Where-Object { $_ -match '^package:' } | Select-Object -First 1
    if ($packageLine -notmatch "name='com.familyvpn.android' versionCode='([0-9]+)' versionName='([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)'") {
        throw 'Release APK must have the expected package and four-part version.'
    }
    $versionCode = [int]$Matches[1]
    $versionName = $Matches[2]
    $sdkLine = $badging | Where-Object { $_ -match '^sdkVersion:' } | Select-Object -First 1
    if ($sdkLine -notmatch "^sdkVersion:'([0-9]+)'") { throw 'Cannot inspect APK minSdk.' }
    $minSdk = [int]$Matches[1]
    $folder = if ($XrayArchive) { "$versionName-xhttp-pilot" } else { $versionName }
    $output = Join-Path $PSScriptRoot "app\build\distribution\$folder"
    New-Item -ItemType Directory -Force -Path $output | Out-Null
    $apkName = "FamilyVPN-$versionName-arm64.apk"
    $apk = Join-Path $output $apkName
    $aligned = Join-Path $output 'aligned-unsigned.apk'
    & (Join-Path $tools 'zipalign.exe') -f -p 4 $unsigned $aligned
    if ($LASTEXITCODE -ne 0) { throw 'APK alignment failed.' }
    $env:FAMILY_VPN_SIGNING_PASSWORD = [System.Net.NetworkCredential]::new('', $password).Password
    & (Join-Path $tools 'apksigner.bat') sign --ks $keyStore --ks-key-alias family-vpn `
        --ks-pass env:FAMILY_VPN_SIGNING_PASSWORD --key-pass env:FAMILY_VPN_SIGNING_PASSWORD `
        --out $apk $aligned
    if ($LASTEXITCODE -ne 0) { throw 'APK signing failed.' }
    & (Join-Path $tools 'apksigner.bat') verify --verbose --print-certs $apk
    if ($LASTEXITCODE -ne 0) { throw 'APK signature verification failed.' }
    $hash = (Get-FileHash -LiteralPath $apk -Algorithm SHA256).Hash.ToLowerInvariant()
    $metadata = [ordered]@{
        schema_version = 1
        application_id = 'com.familyvpn.android'
        version_name = $versionName
        version_code = $versionCode
        min_sdk = $minSdk
        abi = 'arm64-v8a'
        apk_asset = $apkName
        sha256 = $hash
    }
    $utf8 = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText((Join-Path $output 'update.json'), ($metadata | ConvertTo-Json) + "`n", $utf8)
    [System.IO.File]::WriteAllText((Join-Path $output 'SHA256SUMS.txt'), "$hash  $apkName`n", $utf8)
    Get-FileHash -LiteralPath $apk -Algorithm SHA256
} finally {
    Remove-Item Env:FAMILY_VPN_SIGNING_PASSWORD -ErrorAction SilentlyContinue
    $password.Dispose()
}
