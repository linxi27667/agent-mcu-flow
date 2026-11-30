[CmdletBinding()]
param(
    [ValidateSet('Detect', 'Build', 'Flash', 'CaptureRtt', 'ClockCheck', 'RegisterCheck', 'FaultDecode', 'Cycle')]
    [string]$Action = 'Detect',
    [string]$ProjectPath = (Get-Location).Path,
    [ValidateSet('Auto', 'CMake', 'Keil')]
    [string]$BuildSystem = 'Auto',
    [string]$Uvprojx,
    [string]$CMakePreset,
    [string]$BuildDir = 'build',
    [string]$ToolchainFile,
    [string[]]$CMakeConfigureArgs = @(),
    [string]$Firmware,
    [string]$ElfPath,
    [string]$Device,
    [ValidateSet('SWD', 'JTAG', 'FINE')][string]$Interface = 'SWD',
    [ValidateRange(1, 50000)][int]$Speed = 4000,
    [string]$UsbSerial,
    [ValidateRange(0, 15)][int]$RttChannel = 0,
    [ValidateRange(1, 3600)][int]$CaptureSeconds = 30,
    [ValidateRange(1, 10)][int]$RttConnectRetries = 3,
    [ValidateRange(1, 30)][int]$RttRetryDelaySeconds = 2,
    [string]$KeilExe,
    [string]$CMakeExe,
    [string]$JLinkExe,
    [string]$JLinkRttLogger,
    [string]$PythonExe,
    [string]$EvidenceDirectory,
    [switch]$ConfirmOutputSafe,
    [switch]$AllowBuildWarnings,
    [switch]$PreBuildArchCheck,
    [string]$ArchCheckerScript,
    [string]$SvdPath,
    [string]$ClockFamily,
    [double]$HseMhz = 8.0,
    [Nullable[double]]$ExpectSysclkMhz,
    [string[]]$RegisterTargets = @(),
    [string[]]$RegisterExpect = @(),
    [switch]$AutoFaultDecodeOnCrash,
    [string]$TestCommand,
    [string[]]$TestArguments = @(),
    [ValidateRange(0, 60)][int]$TestDelaySeconds = 2,
    [string[]]$RequiredLogPattern = @(),
    [string[]]$ForbiddenLogPattern = @('HardFault', 'FAULT:', 'assert failed')
)

$ErrorActionPreference = 'Stop'

function Find-FirstExisting([string[]]$Candidates) {
    return $Candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } |
        Select-Object -First 1
}

function Find-CommandOrPath([string[]]$Names, [string[]]$Candidates = @()) {
    foreach ($n in $Names) {
        $cmd = Get-Command $n -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) { return $cmd.Source }
    }
    return Find-FirstExisting $Candidates
}

function Find-SeggerTool([string]$Name) {
    $candidates = @(
        "C:\Program Files\SEGGER\JLink\$Name",
        "C:\Program Files (x86)\SEGGER\JLink\$Name"
    )
    foreach ($parent in @('C:\Program Files\SEGGER', 'C:\Program Files (x86)\SEGGER')) {
        if (Test-Path -LiteralPath $parent) {
            $candidates += Get-ChildItem $parent -Directory -Filter 'JLink*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName $Name }
        }
    }
    return Find-CommandOrPath @($Name) $candidates
}

function Require-JLinkParameters {
    if (-not $Device) { throw '-Device is required for J-Link actions.' }
    if (-not $UsbSerial) {
        throw '-UsbSerial is required so the script never selects an ambiguous probe.'
    }
}

function Resolve-BuildSystemMode {
    if ($BuildSystem -ne 'Auto') { return $BuildSystem }
    if ($Uvprojx) { return 'Keil' }
    if ((Test-Path -LiteralPath (Join-Path $ProjectPath 'CMakePresets.json')) -or
        (Test-Path -LiteralPath (Join-Path $ProjectPath 'CMakeLists.txt'))) {
        return 'CMake'
    }
    $keilHits = @(Get-ChildItem -LiteralPath $ProjectPath -Recurse -File -Include '*.uvprojx','*.uvproj' -ErrorAction SilentlyContinue)
    if ($keilHits.Count -ge 1) { return 'Keil' }
    throw "Cannot infer build system in $ProjectPath; pass -BuildSystem CMake or Keil explicitly."
}

function Resolve-KeilProject {
    if ($Uvprojx) { return (Resolve-Path -LiteralPath $Uvprojx).Path }
    $projects = @(Get-ChildItem -LiteralPath $ProjectPath -Recurse -File `
        -Include '*.uvprojx','*.uvproj' -ErrorAction SilentlyContinue)
    if ($projects.Count -ne 1) {
        $projects | Select-Object FullName
        throw "Found $($projects.Count) Keil projects; pass -Uvprojx explicitly."
    }
    return $projects[0].FullName
}

function Resolve-Firmware([string]$PreferredExt = '') {
    if ($Firmware) { return (Resolve-Path -LiteralPath $Firmware).Path }
    $searchDirs = @()
    $candidateBuild = Join-Path $ProjectPath $BuildDir
    if (Test-Path -LiteralPath $candidateBuild) { $searchDirs += $candidateBuild }
    $searchDirs += $ProjectPath

    $patterns = if ($PreferredExt) { @($PreferredExt) } else { @('*.elf', '*.hex', '*.axf') }
    foreach ($dir in $searchDirs) {
        $images = @(Get-ChildItem -LiteralPath $dir -Recurse -File -Include $patterns -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -notmatch '\\(\.git|CMakeFiles)($|\\)' } |
            Sort-Object LastWriteTime -Descending)
        if ($images.Count -gt 0) {
            if ($images.Count -gt 1) {
                Write-Warning "Multiple firmware images found; selecting newest: $($images[0].FullName)"
            }
            return $images[0].FullName
        }
    }
    throw 'No ELF/HEX/AXF found; pass -Firmware explicitly.'
}

function Invoke-ArchPreCheck([string]$LogPath) {
    Invoke-SvdInspector @('arch-check', $ProjectPath) $LogPath 'ARCH'
}

function Invoke-CMakeBuild([string]$LogPath) {
    if (-not $script:CMakeExe) { throw 'cmake.exe not found; install STM32CubeCLT/CMake or pass -CMakeExe.' }
    $lines = New-Object System.Collections.Generic.List[string]
    Push-Location $ProjectPath
    try {
        if ($CMakePreset) {
            Write-Host "[BUILD:CMake] preset=$CMakePreset"
            $cfgOut = & $script:CMakeExe --preset $CMakePreset @CMakeConfigureArgs 2>&1
            $cfgOut | ForEach-Object { $lines.Add($_) }
            if ($LASTEXITCODE -ne 0) { throw "CMake configure (preset=$CMakePreset) failed; see $LogPath" }
            $bldOut = & $script:CMakeExe --build --preset $CMakePreset 2>&1
            $bldOut | ForEach-Object { $lines.Add($_) }
            if ($LASTEXITCODE -ne 0) { throw "CMake build (preset=$CMakePreset) failed; see $LogPath" }
        } else {
            $bDir = [IO.Path]::GetFullPath((Join-Path $ProjectPath $BuildDir))
            $cfgArgs = @('-S', $ProjectPath, '-B', $bDir, '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON')
            if (Get-Command ninja -ErrorAction SilentlyContinue) { $cfgArgs += @('-G', 'Ninja') }
            if ($ToolchainFile) { $cfgArgs += "-DCMAKE_TOOLCHAIN_FILE=$ToolchainFile" }
            $cfgArgs += $CMakeConfigureArgs
            Write-Host "[BUILD:CMake] buildDir=$bDir"
            $cfgOut = & $script:CMakeExe @cfgArgs 2>&1
            $cfgOut | ForEach-Object { $lines.Add($_) }
            if ($LASTEXITCODE -ne 0) { throw "CMake configure failed; see $LogPath" }
            $bldOut = & $script:CMakeExe --build $bDir 2>&1
            $bldOut | ForEach-Object { $lines.Add($_) }
            if ($LASTEXITCODE -ne 0) { throw "CMake build failed; see $LogPath" }
        }
    }
    finally {
        $lines | Set-Content -LiteralPath $LogPath -Encoding utf8
        Pop-Location
    }

    $fullText = ($lines -join "`n")
    $warnMatches = [regex]::Matches($fullText, '(?im):\s*warning:')
    if (-not $AllowBuildWarnings -and $warnMatches.Count -gt 0) {
        throw "CMake build rejected: warnings=$($warnMatches.Count) (pass -AllowBuildWarnings to override) log=$LogPath"
    }
    Write-Host "[BUILD:CMake] PASS warnings=$($warnMatches.Count)"
}

function Invoke-KeilBuild([string]$LogPath) {
    if (-not $script:KeilExe) { throw 'Keil UV4.exe not found; pass -KeilExe.' }
    $project = Resolve-KeilProject
    Write-Host "[BUILD:Keil] $project"
    $null = Start-Process -FilePath $script:KeilExe `
        -ArgumentList @('-b', "`"$project`"", '-j0', '-o', "`"$LogPath`"") `
        -Wait -PassThru -NoNewWindow
    $text = Get-Content -Raw -LiteralPath $LogPath
    $summary = [regex]::Match($text, '(\d+) Error\(s\), (\d+) Warning\(s\)')
    if (-not $summary.Success) { throw "Keil summary missing: $LogPath" }
    $errors = [int]$summary.Groups[1].Value
    $warnings = [int]$summary.Groups[2].Value
    if ($errors -ne 0 -or (-not $AllowBuildWarnings -and $warnings -ne 0)) {
        throw "Keil build rejected: errors=$errors warnings=$warnings log=$LogPath"
    }
    Write-Host "[BUILD:Keil] PASS errors=$errors warnings=$warnings"
}

function Invoke-JLinkFlash([string]$Image, [string]$LogPath) {
    Require-JLinkParameters
    if (-not $ConfirmOutputSafe) {
        throw 'Flash/Cycle requires -ConfirmOutputSafe after checking motors, relays and power outputs.'
    }
    $commandFile = Join-Path ([IO.Path]::GetTempPath()) ("jlink-cycle-{0}.jlink" -f [guid]::NewGuid())
    try {
        @('r', 'h', "loadfile `"$Image`"", 'r', 'g', 'q') |
            Set-Content -LiteralPath $commandFile -Encoding ascii
        $args = @('-USB', $UsbSerial, '-Device', $Device, '-If', $Interface,
                  '-Speed', $Speed, '-AutoConnect', 1, '-NoGui', 1,
                  '-CommandFile', "`"$commandFile`"", '-Log', "`"$LogPath`"")
        Write-Host "[FLASH] device=$Device probe=$UsbSerial image=$Image"
        $null = Start-Process -FilePath $script:JLinkExe -ArgumentList $args -Wait -PassThru -NoNewWindow
        $text = Get-Content -Raw -LiteralPath $LogPath
        if ($text -notmatch 'O\.K\.' -or
            $text -match '(?i)verify failed|cannot connect|connection failed|error:') {
            throw "J-Link program/verify failed: $LogPath"
        }
        Write-Host '[FLASH] PASS program/verify'
    }
    finally {
        Remove-Item -LiteralPath $commandFile -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-SvdInspector([string[]]$InspectorArgs, [string]$OutJsonPath, [string]$Tag) {
    $amfCmd = Get-Command 'agent-mcu' -ErrorAction SilentlyContinue
    if ($amfCmd) {
        Write-Host "[$Tag] agent-mcu $($InspectorArgs -join ' ')"
        $output = & $amfCmd.Source @InspectorArgs --json 2>&1
    } else {
        $uvCmd = Get-Command 'uv' -ErrorAction SilentlyContinue
        if (-not $uvCmd) { throw 'Neither agent-mcu nor uv found in PATH.' }
        Write-Host "[$Tag] uv run agent-mcu $($InspectorArgs -join ' ')"
        $output = & $uvCmd.Source run agent-mcu @InspectorArgs --json 2>&1
    }
    $exitCode = $LASTEXITCODE
    $output | Set-Content -LiteralPath $OutJsonPath -Encoding utf8
    if ($exitCode -ne 0) {
        throw "$Tag failed (exit=$exitCode); report=$OutJsonPath`n$($output -join "`n")"
    }
    Write-Host "[$Tag] PASS report=$OutJsonPath"
}

function Invoke-ClockVerification([string]$OutJsonPath) {
    Require-JLinkParameters
    $fam = if ($ClockFamily) { $ClockFamily } else { $Device }
    $cmdArgs = @(
        'clock-check', '--backend', 'jlink',
        '--device', $Device, '--interface', $Interface, '--speed', $Speed,
        '--usb-serial', $UsbSerial,
        '--family', $fam, '--hse-mhz', $HseMhz
    )
    if ($null -ne $ExpectSysclkMhz) {
        $cmdArgs += @('--expect-sysclk-mhz', $ExpectSysclkMhz)
    }
    Invoke-SvdInspector $cmdArgs $OutJsonPath 'CLOCK'
}

function Invoke-RegisterVerification([string]$OutJsonPath) {
    Require-JLinkParameters
    if (-not $RegisterTargets -or $RegisterTargets.Count -eq 0) {
        throw 'RegisterCheck requires -RegisterTargets (e.g. @("RCC.CR","RCC.CFGR")).'
    }
    $cmdArgs = @(
        'svd-read', '--backend', 'jlink',
        '--device', $Device, '--interface', $Interface, '--speed', $Speed,
        '--usb-serial', $UsbSerial
    )
    if ($SvdPath) { $cmdArgs += @('--svd', $SvdPath) }
    $cmdArgs += '--registers'
    $cmdArgs += $RegisterTargets
    foreach ($ex in $RegisterExpect) { $cmdArgs += @('--expect', $ex) }
    Invoke-SvdInspector $cmdArgs $OutJsonPath 'SVD-REG'
}

function Invoke-FaultDecode([string]$OutJsonPath) {
    Require-JLinkParameters
    $cmdArgs = @(
        'fault-decode', '--backend', 'jlink',
        '--device', $Device, '--interface', $Interface, '--speed', $Speed,
        '--usb-serial', $UsbSerial
    )
    $elf = $ElfPath
    if (-not $elf -and $Firmware -and ($Firmware -match '\.(elf|axf)$')) { $elf = $Firmware }
    if ($elf -and (Test-Path -LiteralPath $elf)) { $cmdArgs += @('--elf', $elf) }
    Invoke-SvdInspector $cmdArgs $OutJsonPath 'FAULT'
}

function Invoke-RttCapture([string]$LogPath, [string]$FaultReportPath) {
    Require-JLinkParameters
    $args = @('-Device', $Device, '-If', $Interface, '-Speed', $Speed,
              '-USB', $UsbSerial, '-RTTChannel', $RttChannel, "`"$LogPath`"")
    Write-Host "[RTT] channel=$RttChannel duration=${CaptureSeconds}s log=$LogPath"
    $process = $null
    for ($attempt = 1; $attempt -le $RttConnectRetries; $attempt++) {
        Remove-Item -LiteralPath $LogPath -Force -ErrorAction SilentlyContinue
        $process = Start-Process -FilePath $script:JLinkRttLogger -ArgumentList $args -PassThru -NoNewWindow
        Start-Sleep -Milliseconds 800
        $process.Refresh()
        $hasData = (Test-Path -LiteralPath $LogPath) -and (Get-Item -LiteralPath $LogPath).Length -gt 0
        if (-not $process.HasExited -or $hasData) { break }
        if ($attempt -lt $RttConnectRetries) {
            Write-Warning "RTT connect attempt $attempt failed; retrying in ${RttRetryDelaySeconds}s."
            Start-Sleep -Seconds $RttRetryDelaySeconds
        }
    }
    $hasData = (Test-Path -LiteralPath $LogPath) -and (Get-Item -LiteralPath $LogPath).Length -gt 0
    if ($null -eq $process -or ($process.HasExited -and -not $hasData)) {
        if ($AutoFaultDecodeOnCrash) {
            Write-Warning 'RTT failed to connect; attempting automatic Cortex-M fault decode...'
            try { Invoke-FaultDecode $FaultReportPath } catch { Write-Warning $_.Exception.Message }
        }
        throw "RTT failed to connect after $RttConnectRetries attempts."
    }
    try {
        if ($TestCommand) {
            Start-Sleep -Seconds $TestDelaySeconds
            Write-Host "[TEST] $TestCommand $($TestArguments -join ' ')"
            & $TestCommand @TestArguments
            if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {
                throw "Test command failed with exit code $LASTEXITCODE"
            }
        }
        $deadline = [DateTime]::UtcNow.AddSeconds($CaptureSeconds)
        while (-not $process.HasExited -and [DateTime]::UtcNow -lt $deadline) {
            Start-Sleep -Milliseconds 200
            $process.Refresh()
        }
    }
    finally {
        if (-not $process.HasExited) {
            Stop-Process -Id $process.Id -Force
            $process.WaitForExit()
        }
    }
    if (-not (Test-Path -LiteralPath $LogPath)) { throw "RTT output was not created: $LogPath" }
    $text = Get-Content -Raw -LiteralPath $LogPath
    $failures = @()
    foreach ($pattern in $RequiredLogPattern) {
        if ($text -notmatch $pattern) { $failures += "required pattern missing: $pattern" }
    }
    $crashHit = $false
    foreach ($pattern in $ForbiddenLogPattern) {
        if ($text -match $pattern) {
            $failures += "forbidden pattern found: $pattern"
            $crashHit = $true
        }
    }
    if ($crashHit -and $AutoFaultDecodeOnCrash) {
        Write-Warning 'Forbidden fault pattern hit in RTT; collecting Cortex-M SCB fault snapshot...'
        try { Invoke-FaultDecode $FaultReportPath } catch { Write-Warning $_.Exception.Message }
    }
    if ($failures) { throw "RTT acceptance failed: $($failures -join '; ')" }
    Write-Host "[RTT] PASS bytes=$((Get-Item -LiteralPath $LogPath).Length)"
}

# ==================== 主入口 ====================
$ProjectPath = (Resolve-Path -LiteralPath $ProjectPath).Path
if (-not $EvidenceDirectory) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $EvidenceDirectory = Join-Path $ProjectPath "logs\jlink-cycle-$stamp"
}
$EvidenceDirectory = [IO.Path]::GetFullPath($EvidenceDirectory)
if ($Action -ne 'Detect') {
    New-Item -ItemType Directory -Force -Path $EvidenceDirectory | Out-Null
}

if (-not $KeilExe) {
    $KeilExe = Find-FirstExisting @(
        'C:\Keil_v5\UV4\UV4.exe', 'C:\Keil\UV4\UV4.exe',
        'D:\Keil_v5\UV4\UV4.exe', 'E:\Keil_v5\UV4\UV4.exe'
    )
}
if (-not $CMakeExe) {
    $clt = Get-ChildItem 'C:\ST' -Directory -Filter 'STM32CubeCLT*' -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending | Select-Object -First 1 -ExpandProperty FullName
    $CMakeExe = Find-CommandOrPath @('cmake') @(
        $(if ($clt) { Join-Path $clt 'CMake\bin\cmake.exe' }),
        'C:\Program Files\CMake\bin\cmake.exe'
    )
}
if (-not $JLinkExe) { $JLinkExe = Find-SeggerTool 'JLink.exe' }
if (-not $JLinkRttLogger) { $JLinkRttLogger = Find-SeggerTool 'JLinkRTTLogger.exe' }
if (-not $PythonExe) { $PythonExe = Find-CommandOrPath @('python', 'python3') }

$script:KeilExe = $KeilExe
$script:CMakeExe = $CMakeExe
$script:JLinkExe = $JLinkExe
$script:JLinkRttLogger = $JLinkRttLogger
$script:PythonExe = $PythonExe

$archLog = Join-Path $EvidenceDirectory 'arch-check.json'
$buildLog = Join-Path $EvidenceDirectory 'build.log'
$flashLog = Join-Path $EvidenceDirectory 'jlink-flash.log'
$clockJson = Join-Path $EvidenceDirectory 'clock-check.json'
$regJson = Join-Path $EvidenceDirectory 'register-check.json'
$rttLog = Join-Path $EvidenceDirectory 'rtt.log'
$faultJson = Join-Path $EvidenceDirectory 'fault-decode.json'

if ($Action -eq 'Detect') {
    [pscustomobject]@{
        ProjectPath = $ProjectPath
        BuildSystem = $BuildSystem
        CMakeExe = $CMakeExe
        KeilExe = $KeilExe
        PythonExe = $PythonExe
        JLinkExe = $JLinkExe
        JLinkRttLogger = $JLinkRttLogger
        CMakePresets = (Test-Path -LiteralPath (Join-Path $ProjectPath 'CMakePresets.json'))
        CMakeLists = (Test-Path -LiteralPath (Join-Path $ProjectPath 'CMakeLists.txt'))
        KeilProjects = @(Get-ChildItem $ProjectPath -Recurse -File -Include '*.uvprojx','*.uvproj' -ErrorAction SilentlyContinue).FullName
        FirmwareImages = @(Get-ChildItem $ProjectPath -Recurse -File -Include '*.elf','*.hex','*.axf' -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -notmatch '\\(\.git|CMakeFiles)($|\\)' }).FullName
    } | Format-List
    return
}

if ($PreBuildArchCheck -and $Action -in @('Build', 'Cycle')) {
    Invoke-ArchPreCheck $archLog
}

if ($Action -in @('Build', 'Cycle')) {
    $mode = Resolve-BuildSystemMode
    if ($mode -eq 'CMake') { Invoke-CMakeBuild $buildLog } else { Invoke-KeilBuild $buildLog }
}

if ($Action -in @('Flash', 'Cycle')) {
    if (-not $JLinkExe) { throw 'JLink.exe not found; pass -JLinkExe.' }
    Invoke-JLinkFlash (Resolve-Firmware) $flashLog
}

if ($Action -eq 'ClockCheck' -or ($Action -eq 'Cycle' -and $null -ne $ExpectSysclkMhz)) {
    if (-not $JLinkExe) { throw 'JLink.exe not found; pass -JLinkExe.' }
    Start-Sleep -Milliseconds 300
    Invoke-ClockVerification $clockJson
}

if ($Action -eq 'RegisterCheck' -or ($Action -eq 'Cycle' -and $RegisterTargets.Count -gt 0)) {
    if (-not $JLinkExe) { throw 'JLink.exe not found; pass -JLinkExe.' }
    Invoke-RegisterVerification $regJson
}

if ($Action -eq 'FaultDecode') {
    if (-not $JLinkExe) { throw 'JLink.exe not found; pass -JLinkExe.' }
    Invoke-FaultDecode $faultJson
}

if ($Action -in @('CaptureRtt', 'Cycle')) {
    if (-not $JLinkRttLogger) { throw 'JLinkRTTLogger.exe not found; pass -JLinkRttLogger.' }
    Invoke-RttCapture $rttLog $faultJson
}

Write-Host "[CYCLE] PASS evidence=$EvidenceDirectory"
