[CmdletBinding()]
param(
    [ValidateSet('Detect', 'Build', 'Flash', 'Capture', 'Cycle')]
    [string]$Action = 'Detect',
    [string]$ProjectPath = (Get-Location).Path,
    [string]$Target = 'esp32s3',
    [string]$Port,
    [ValidateRange(1200, 4000000)][int]$Baud = 115200,
    [ValidateRange(1, 3600)][int]$CaptureSeconds = 15,
    [string]$IdfPath = $env:IDF_PATH,
    [string]$PythonExe,
    [string]$PinmapPath,
    [string]$EvidenceDirectory,
    [switch]$ConfirmOutputSafe,
    [switch]$PreBuildArchCheck,
    [switch]$PreBuildPinAudit,
    [switch]$ResetOnCapture,
    [switch]$AutoFaultDecodeOnCrash,
    [string[]]$RequiredLogPattern = @(),
    [string[]]$ForbiddenLogPattern = @('Guru Meditation Error', 'Task watchdog got triggered', 'Stack canary watchpoint', 'Brownout detector was triggered')
)

$ErrorActionPreference = 'Stop'

function Find-CommandOrPath([string[]]$Names, [string[]]$Candidates = @()) {
    foreach ($n in $Names) {
        $cmd = Get-Command $n -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) { return $cmd.Source }
    }
    return $Candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
}

function Find-EspIdfPath([string]$Explicit) {
    if ($Explicit -and (Test-Path -LiteralPath $Explicit)) {
        return (Resolve-Path -LiteralPath $Explicit).Path
    }
    $roots = @(
        'C:\Espressif\frameworks',
        (Join-Path $HOME 'esp'),
        '/opt/esp'
    )
    $candidates = @()
    foreach ($r in $roots) {
        if (Test-Path -LiteralPath $r) {
            $candidates += Get-ChildItem -LiteralPath $r -Directory -Filter 'esp-idf*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending | ForEach-Object { $_.FullName }
            $direct = Join-Path $r 'idf'
            if (Test-Path -LiteralPath $direct) { $candidates += $direct }
        }
    }
    return $candidates | Where-Object { Test-Path -LiteralPath (Join-Path $_ 'tools\idf.py') } | Select-Object -First 1
}

function Ensure-IdfEnvironment([string]$ResolvedIdfPath) {
    if (Get-Command 'idf.py' -ErrorAction SilentlyContinue) { return }
    if (-not $ResolvedIdfPath) {
        throw 'ESP-IDF not found. Set $env:IDF_PATH, pass -IdfPath, or install ESP-IDF into a standard directory.'
    }
    $exportPs1 = Join-Path $ResolvedIdfPath 'export.ps1'
    if (Test-Path -LiteralPath $exportPs1) {
        Write-Host "[IDF] Sourcing $exportPs1"
        . $exportPs1 | Out-Null
        return
    }
    throw "idf.py is not in PATH and $exportPs1 was not found. Source ESP-IDF export script first."
}

function Invoke-AgentMcu([string[]]$CliArgs, [string]$OutJsonPath, [string]$Tag) {
    $amfCmd = Get-Command 'agent-mcu' -ErrorAction SilentlyContinue
    if ($amfCmd) {
        Write-Host "[$Tag] agent-mcu $($CliArgs -join ' ')"
        $output = & $amfCmd.Source @CliArgs --json 2>&1
    } else {
        $uvCmd = Get-Command 'uv' -ErrorAction SilentlyContinue
        if (-not $uvCmd) { throw 'Neither agent-mcu nor uv found in PATH.' }
        Write-Host "[$Tag] uv run agent-mcu $($CliArgs -join ' ')"
        $output = & $uvCmd.Source run agent-mcu @CliArgs --json 2>&1
    }
    $exitCode = $LASTEXITCODE
    $output | Set-Content -LiteralPath $OutJsonPath -Encoding utf8
    if ($exitCode -ne 0) {
        throw "$Tag failed (exit=$exitCode); report=$OutJsonPath`n$($output -join "`n")"
    }
    Write-Host "[$Tag] PASS report=$OutJsonPath"
}

function Invoke-IdfBuild([string]$LogPath) {
    Ensure-IdfEnvironment $script:ResolvedIdfPath
    $lines = New-Object System.Collections.Generic.List[string]
    Push-Location $ProjectPath
    try {
        $sdkconfig = Join-Path $ProjectPath 'sdkconfig'
        if (-not (Test-Path -LiteralPath $sdkconfig) -and $Target) {
            Write-Host "[BUILD:ESP-IDF] idf.py set-target $Target"
            & idf.py set-target $Target 2>&1 | ForEach-Object { $lines.Add($_) }
            if ($LASTEXITCODE -ne 0) { throw "idf.py set-target $Target failed; see $LogPath" }
        }
        Write-Host '[BUILD:ESP-IDF] idf.py build'
        & idf.py build 2>&1 | ForEach-Object { $lines.Add($_) }
        if ($LASTEXITCODE -ne 0) { throw "idf.py build failed; see $LogPath" }
    }
    finally {
        $lines | Set-Content -LiteralPath $LogPath -Encoding utf8
        Pop-Location
    }
    Write-Host "[BUILD:ESP-IDF] PASS log=$LogPath"
}

function Invoke-IdfFlash([string]$LogPath) {
    if (-not $ConfirmOutputSafe) {
        throw 'Flash/Cycle requires -ConfirmOutputSafe after verifying attached power loads and actuators are safe.'
    }
    if (-not $Port) {
        throw '-Port is required for Flash/Cycle (e.g. -Port COM6 or -Port /dev/ttyACM0).'
    }
    Ensure-IdfEnvironment $script:ResolvedIdfPath
    $lines = New-Object System.Collections.Generic.List[string]
    Push-Location $ProjectPath
    try {
        Write-Host "[FLASH:ESP-IDF] idf.py -p $Port flash"
        & idf.py -p $Port flash 2>&1 | ForEach-Object { $lines.Add($_) }
        if ($LASTEXITCODE -ne 0) { throw "idf.py flash failed; see $LogPath" }
    }
    finally {
        $lines | Set-Content -LiteralPath $LogPath -Encoding utf8
        Pop-Location
    }
    Write-Host "[FLASH:ESP-IDF] PASS log=$LogPath"
}

function Invoke-SerialCapture([string]$LogPath, [string]$FaultJsonPath) {
    if (-not $Port) {
        throw '-Port is required for Capture/Cycle.'
    }
    if (-not $script:PythonExe) {
        throw 'Python executable not found; pass -PythonExe.'
    }
    $captureScript = Join-Path $PSScriptRoot 'serial-capture.py'
    if (-not (Test-Path -LiteralPath $captureScript)) {
        throw "serial-capture.py not found at $captureScript"
    }
    $pyArgs = @(
        $captureScript,
        '--port', $Port,
        '--baud', $Baud,
        '--seconds', $CaptureSeconds,
        '--out', $LogPath
    )
    if ($ResetOnCapture) { $pyArgs += '--reset' }
    foreach ($pat in $RequiredLogPattern) { $pyArgs += @('--required', $pat) }
    foreach ($pat in $ForbiddenLogPattern) { $pyArgs += @('--forbidden', $pat) }

    Write-Host "[CAPTURE] port=$Port baud=$Baud duration=${CaptureSeconds}s log=$LogPath"
    & $script:PythonExe @pyArgs
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        if ($AutoFaultDecodeOnCrash -and (Test-Path -LiteralPath $LogPath)) {
            $elf = Get-ChildItem (Join-Path $ProjectPath 'build') -Filter '*.elf' -File -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -ne 'bootloader.elf' } | Select-Object -First 1 -ExpandProperty FullName
            $decodeArgs = @('esp-fault-decode', $LogPath, '--chip', $Target)
            if ($elf) { $decodeArgs += @('--elf', $elf) }
            try { Invoke-AgentMcu $decodeArgs $FaultJsonPath 'ESP-FAULT' } catch { Write-Warning $_.Exception.Message }
        }
        throw "Serial capture failed (exit=$exitCode); log=$LogPath"
    }
    Write-Host "[CAPTURE] PASS log=$LogPath"
}

# ==================== Main Entry ====================
$ProjectPath = (Resolve-Path -LiteralPath $ProjectPath).Path
$script:ResolvedIdfPath = Find-EspIdfPath $IdfPath
$script:PythonExe = if ($PythonExe) { $PythonExe } else { Find-CommandOrPath @('python', 'python3') }

if (-not $PinmapPath) {
    $defaultPinmap = Join-Path $ProjectPath 'docs\pinmap.json'
    if (Test-Path -LiteralPath $defaultPinmap) { $PinmapPath = $defaultPinmap }
}

if (-not $EvidenceDirectory) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $EvidenceDirectory = Join-Path $ProjectPath "logs\espidf-cycle-$stamp"
}
$EvidenceDirectory = [IO.Path]::GetFullPath($EvidenceDirectory)
if ($Action -ne 'Detect') {
    New-Item -ItemType Directory -Force -Path $EvidenceDirectory | Out-Null
}

if ($Action -eq 'Detect') {
    $idfCmd = Get-Command 'idf.py' -ErrorAction SilentlyContinue
    [pscustomobject]@{
        ProjectPath = $ProjectPath
        Target = $Target
        IdfPath = $script:ResolvedIdfPath
        IdfPyInPath = [bool]$idfCmd
        PythonExe = $script:PythonExe
        PinmapPath = $PinmapPath
        SdkconfigDefaults = (Test-Path -LiteralPath (Join-Path $ProjectPath 'sdkconfig.defaults'))
        CMakeLists = (Test-Path -LiteralPath (Join-Path $ProjectPath 'CMakeLists.txt'))
    } | Format-List
    return
}

$archLog = Join-Path $EvidenceDirectory 'arch-check.json'
$pinLog = Join-Path $EvidenceDirectory 'pin-audit.json'
$buildLog = Join-Path $EvidenceDirectory 'build.log'
$flashLog = Join-Path $EvidenceDirectory 'flash.log'
$serialLog = Join-Path $EvidenceDirectory 'serial.log'
$faultJson = Join-Path $EvidenceDirectory 'esp-fault-decode.json'

if ($PreBuildArchCheck -and $Action -in @('Build', 'Cycle')) {
    Invoke-AgentMcu @('arch-check', $ProjectPath, '--strict') $archLog 'ARCH'
}

if ($PreBuildPinAudit -and $PinmapPath -and $Action -in @('Build', 'Cycle')) {
    Invoke-AgentMcu @('esp-pin-audit', $PinmapPath) $pinLog 'PIN-AUDIT'
}

if ($Action -in @('Build', 'Cycle')) {
    Invoke-IdfBuild $buildLog
}

if ($Action -in @('Flash', 'Cycle')) {
    Invoke-IdfFlash $flashLog
}

if ($Action -in @('Capture', 'Cycle')) {
    Invoke-SerialCapture $serialLog $faultJson
}

Write-Host "[CYCLE] PASS evidence=$EvidenceDirectory"
