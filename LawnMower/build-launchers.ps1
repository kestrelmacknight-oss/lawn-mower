# Builds "Lawn Mower.exe" plus "Auto Clipper.exe" and "Review Clips.exe" (kept so older
# Stream Deck buttons still work) with the C# compiler that ships with Windows' .NET Framework.
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$icon = Join-Path $PSScriptRoot 'assets\lawnmower.ico'
foreach ($name in 'Lawn Mower', 'Auto Clipper', 'Review Clips') {
    & $csc -nologo -target:winexe "-win32icon:$icon" "-out:$PSScriptRoot\$name.exe" "$PSScriptRoot\launcher\Launcher.cs"
    if ($LASTEXITCODE) { throw "Building $name.exe failed" }
}
Write-Host 'Built Lawn Mower.exe, Auto Clipper.exe and Review Clips.exe'
