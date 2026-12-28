# Builds the Android app and puts it where Settings -> Phone app offers it for download:
#   ..\data\phone-app\nova-harness.apk
# The build tools live in %LOCALAPPDATA%\nova-android (portable JDK, Android SDK, Gradle), so nothing is installed
# system-wide and no administrator rights are needed. Delete that folder to remove them.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$tools = Join-Path $env:LOCALAPPDATA "nova-android"
$jdk = Get-ChildItem $tools -Directory -Filter "jdk-*" | Select-Object -First 1
$gradle = Get-ChildItem $tools -Directory -Filter "gradle-*" | Select-Object -First 1
if (-not $jdk -or -not $gradle -or -not (Test-Path "$tools\sdk\cmdline-tools\latest")) {
    throw "Build tools missing in $tools (jdk-*, gradle-*, sdk\cmdline-tools\latest). See phone-app\README.md."
}
$env:JAVA_HOME = $jdk.FullName
$env:ANDROID_HOME = "$tools\sdk"
$env:ANDROID_SDK_ROOT = $env:ANDROID_HOME
$env:Path = "$($jdk.FullName)\bin;$($gradle.FullName)\bin;$env:ANDROID_HOME\cmdline-tools\latest\bin;$env:Path"

# SDK packages the build needs (first run only; accepting the Android SDK licence)
if (-not (Test-Path "$env:ANDROID_HOME\platforms\android-35")) {
    $yes = @("y") * 20
    $yes | & sdkmanager.bat --sdk_root="$env:ANDROID_HOME" --licenses | Out-Null
    & sdkmanager.bat --sdk_root="$env:ANDROID_HOME" "platforms;android-35" "build-tools;34.0.0"
}
"sdk.dir=$($env:ANDROID_HOME -replace '\\', '\\')" | Set-Content -Encoding ascii local.properties

& gradle.bat --no-daemon -q assembleRelease
$apk = "app\build\outputs\apk\release\app-release.apk"
if (-not (Test-Path $apk)) { throw "Build finished but $apk is missing." }
$out = Join-Path $PSScriptRoot "..\data\phone-app"
New-Item -ItemType Directory -Force $out | Out-Null
Copy-Item $apk (Join-Path $out "nova-harness.apk") -Force
Write-Host "Built $(Resolve-Path (Join-Path $out 'nova-harness.apk'))"
