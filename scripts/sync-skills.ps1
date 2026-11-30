[CmdletBinding()]
param(
    [string]$SkillRoot,
    [string]$MountName,
    [ValidateSet('Junction', 'Copy')]
    [string]$Mode = 'Junction',
    [string[]]$TargetRoots = @(
        "$env:USERPROFILE\.gemini\config\skills",
        "$env:USERPROFILE\.agents\skills",
        "$env:USERPROFILE\.cursor\skills",
        "$env:USERPROFILE\.codex\skills",
        "$env:USERPROFILE\.claude\skills"
    )
)

$ErrorActionPreference = "Stop"

if (-not $SkillRoot) {
    $SkillRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
} else {
    $SkillRoot = (Resolve-Path -LiteralPath $SkillRoot).Path
}

if (-not (Test-Path -LiteralPath (Join-Path $SkillRoot "SKILL.md"))) {
    throw "SkillRoot does not contain SKILL.md: $SkillRoot"
}

if (-not $MountName) {
    $MountName = Split-Path $SkillRoot -Leaf
}

foreach ($root in $TargetRoots) {
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $dest = Join-Path $root $MountName
    if (Test-Path -LiteralPath $dest) {
        $item = Get-Item -LiteralPath $dest -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            cmd /c rmdir "`"$dest`"" | Out-Null
        } else {
            Remove-Item -LiteralPath $dest -Recurse -Force
        }
    }
    if ($Mode -eq 'Junction') {
        New-Item -ItemType Junction -Path $dest -Target $SkillRoot | Out-Null
        Write-Host "Linked [Junction]: $dest -> $SkillRoot"
    } else {
        Copy-Item -LiteralPath $SkillRoot -Destination $dest -Recurse -Force
        Write-Host "Synced [Copy]: $dest"
    }
}
