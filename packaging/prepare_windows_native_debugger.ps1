# Build tooling only, on a disposable GitHub-hosted Windows runner.
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:OS -ne 'Windows_NT' -or
    -not [IO.Path]::IsPathRooted($env:RUNNER_TEMP) -or -not (Test-Path $env:RUNNER_TEMP -PathType Container)) {
    throw 'Native debugger setup requires an isolated Windows CI runner.'
}
$root = Join-Path $env:RUNNER_TEMP 'commsplan-debugger-setup'
if (Test-Path -LiteralPath $root) { throw 'Debugger setup evidence directory already exists.' }
$parent = Get-Item -LiteralPath $env:RUNNER_TEMP -Force
if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Runner temp must not be a reparse point.' }
New-Item -ItemType Directory -Path $root | Out-Null
$report = @{state='unavailable'; purpose='diagnostic-only-not-qualification'; sdk_payload_download_possible=$true}
function Save-Report { $report | ConvertTo-Json -Depth 4 | Set-Content (Join-Path $root 'result.json') -Encoding utf8 }
function Is-MicrosoftSigned($path) {
    $signature = Get-AuthenticodeSignature -LiteralPath $path
    return $signature.Status -eq 'Valid' -and $signature.SignerCertificate.Subject -match '(^|,\s*)O=Microsoft Corporation(,|$)'
}
try {
    $cdb = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\Debuggers\x64\cdb.exe'
    if (-not (Test-Path $cdb -PathType Leaf)) {
        # Reuse the existing SDK's signed bootstrapper. Feature payloads may be
        # downloaded by Microsoft's installer; this is not an offline claim.
        $sdk = Get-ItemProperty 'HKLM:\Software\Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' |
            Where-Object { $_.DisplayName -match 'Windows Software Development Kit' -and $_.BundleCachePath } |
            Sort-Object DisplayVersion -Descending | Select-Object -First 1
        if (-not $sdk -or -not (Test-Path $sdk.BundleCachePath -PathType Leaf)) {
            $report.reason='signed-sdk-cache-unavailable'; Save-Report; return
        }
        if (-not (Is-MicrosoftSigned $sdk.BundleCachePath)) {
            $report.reason='sdk-signature-not-approved'; Save-Report; return
        }
        $report.sdk_installer_sha256=(Get-FileHash -LiteralPath $sdk.BundleCachePath -Algorithm SHA256).Hash.ToLowerInvariant()
        $report.sdk_version=$sdk.DisplayVersion
        $setup = Start-Process -FilePath $sdk.BundleCachePath -ArgumentList @('/features','OptionId.WindowsDesktopDebuggers','/q','/norestart','/ceip','off') -PassThru
        if (-not $setup.WaitForExit(300000)) {
            Stop-Process -Id $setup.Id -Force -ErrorAction SilentlyContinue
            $report.reason='sdk-feature-timeout'; Save-Report; return
        }
        $report.sdk_exit_code=$setup.ExitCode
        if ($setup.ExitCode -ne 0) {
            $report.reason='sdk-feature-did-not-complete-cleanly'; Save-Report; return
        }
    }
    if (-not (Test-Path $cdb -PathType Leaf) -or -not (Is-MicrosoftSigned $cdb)) {
        $report.reason='microsoft-signed-debugger-unavailable'; Save-Report; return
    }
    $report.state='ready'
    $report.cdb_path=$cdb
    $report.cdb_sha256=(Get-FileHash -LiteralPath $cdb -Algorithm SHA256).Hash.ToLowerInvariant()
    Save-Report
} catch {
    $report.reason='debugger-setup-error'
    $report.detail=$_.Exception.Message
    Save-Report
}
