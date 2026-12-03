<#
Real-card acceptance test for the knulli image burner (M5) on Windows.

Run in a PowerShell window that is already Administrator (the raw write and the
volume dismount both need it):

    .\tests\hardware_test.ps1 -Target 4 -Image C:\knulli\knulli-h700-universal-20260511.img.gz -Model rg-cubexx

Overrides mirror tests/hardware_test.sh:

    -Target   Get-Disk number, or the full "\\.\PhysicalDriveN" path
    -Image    .img or .img.gz to flash
    -Model    board slug to pin (select = no pin)
    -Verify   $false skips the slow read-back pass
    -Burner   burner executable (default: dist\knulli-burner.exe if it exists)
    -Py       python interpreter (default: python)
    -Work     scratch directory (default: $env:TEMP\knulli-burner-hardware)

Exit code is the number of failed checks.
#>

param(
    [string]$Target = $env:TARGET,
    [string]$Image  = $env:IMAGE,
    [string]$Model  = $env:MODEL,
    [bool]  $Verify = ($env:VERIFY -ne "0"),
    [string]$Burner = $env:BURNER,
    [string]$Py     = $env:PY,
    [string]$Work   = $env:WORK
)

$ErrorActionPreference = "Stop"
if (-not $Model) { $Model = "rg-cubexx" }
if (-not $Py) { $Py = "python" }
if (-not $Work) { $Work = Join-Path $env:TEMP "knulli-burner-hardware" }
New-Item -ItemType Directory -Force -Path $Work | Out-Null

if (-not $Burner -and (Test-Path ".\dist\knulli-burner.exe")) {
    $Burner = ".\dist\knulli-burner.exe"
}

$pass = 0
$fail = 0

function Report($ok, [string]$what) {
    # $pass/$fail are script-scope: a plain `$pass++` inside a function would
    # only increment a local copy and the final tally would always be 0.
    if ($ok) { $script:pass++; Write-Host "  PASS: $what" }
    else     { $script:fail++; Write-Host "  FAIL: $what" }
}

# Runs the burner CLI (frozen exe when available, source otherwise) and returns
# only its exit code. Two traps: the parameter cannot be named $args (PowerShell's
# automatic variable of that name shadows a function parameter and swallows the
# arguments), and the child's stdout must go to the console via Write-Host -
# anything written to the output stream becomes part of the function's return
# value, so `Invoke-Burner ... -eq 0` would compare a list of log lines against 0
# and always report a failure.
function Invoke-Burner([string[]]$argv) {
    if ($Burner) { & $Burner @argv | Write-Host }
    else         { & $Py "-m" "burner.cli" @argv | Write-Host }
    return $LASTEXITCODE
}

# ---------------------------------------------------------------- 0. safety
if (-not $Target) {
    Write-Host 'ERROR: -Target is required (a Get-Disk number, or "\\.\PhysicalDriveN")'
    exit 1
}

if ($Target -match "PhysicalDrive(\d+)") { $number = [int]$Matches[1] }
elseif ($Target -match "^\d+$") { $number = [int]$Target }
else {
    Write-Host 'ERROR: -Target must be a disk number or "\\.\PhysicalDriveN"'
    exit 1
}
$device = "\\.\PhysicalDrive" + $number

$disk = Get-Disk -Number $number -ErrorAction SilentlyContinue
if (-not $disk) { Write-Host "ERROR: disk $number does not exist"; exit 1 }
if ($disk.IsSystem -or $disk.IsBoot) {
    Write-Host "ERROR: disk $number is the system disk; refusing to flash it"
    exit 1
}
if ($disk.Size -lt 16GB) {
    Write-Host ("ERROR: card is smaller than 16 GB ({0} GB)" -f [math]::Round($disk.Size / 1GB, 2))
    exit 1
}

Write-Host "=== knulli burner real-card test ==="
Write-Host ("Target: {0}  ({1}, BusType {2}, {3} GB)" -f $device, $disk.FriendlyName,
            $disk.BusType, [math]::Round($disk.Size / 1GB, 1))
Write-Host "Image : $Image   Model: $Model"

Report (@("SD", "MMC", "USB") -contains $disk.BusType) "target is an SD/MMC/USB device"

$letters = (Get-Partition -DiskNumber $number | Where-Object { $_.DriveLetter }).DriveLetter
if ($letters) {
    Write-Host ("Card is mounted ({0}) - dismounting, scoped to disk {1}" -f ($letters -join ", "), $number)
    # Locking/dismounting does not remove the drive letter, so the check is that
    # the burner reports every volume of this disk as released.
    Report ((Invoke-Burner @("unmount", "--device", $device)) -eq 0) `
        "target volumes locked and dismounted"
} else {
    Report $true "target had no mounted volumes"
}

# ---------------------------------------------------------------- 1. flash
Write-Host "=== 1. Flash (stream + read-back verify) ==="
$flashArgs = @("flash", "--image", $Image, "--target", $device, "--model", $Model,
               "--countdown", "5")
if (-not $Verify) { $flashArgs += "--no-verify" }
Report ((Invoke-Burner $flashArgs) -eq 0) "flash + verification finished"

# ---------------------------------------------------------------- 2-4. card checks
Write-Host "=== 2-4. Boot partition self-check, pin, untouched regions, GPT ==="
$reportPath = Join-Path $Work "card_report.json"
& $Py (Join-Path $PSScriptRoot "..\tools\hardware_check.py") `
    --device $device --image $Image --model $Model --json $reportPath

if (Test-Path $reportPath) {
    try {
        $r = Get-Content $reportPath -Raw | ConvertFrom-Json
        Report ($r.ok) "card passes the post-flash checks"
        Report ($r.boot_partition.offset -gt 0) `
            "boot FAT located on the card (partition '$($r.gpt_partition_name)' at offset $($r.boot_partition.offset))"
        Report ($r.gpt_ok) ("partition table valid: primary entry array at LBA {0}, backup at LBA {1} (end of card)" -f
                            $r.gpt_entry_lba, $r.gpt_backup_lba)
        Report ($r.head_identical) "LBA 2 up to the boot FAT is byte-identical to the source image"
        Report ($r.pin_matches_model) "pinned model readable from the card (expected $Model)"
        foreach ($note in $r.notes) { Write-Host "  note: $note" }
        Write-Host ("  boot FAT at {0} ({1} GiB), free clusters {2} (expected {3})" -f
                    $r.boot_partition.offset, [math]::Round($r.boot_partition.size / 1GB, 2),
                    $r.free, $r.expected)
    } catch {
        Report $false "could not read the card report: $_"
    }
} else {
    Report $false "hardware_check.py produced no report"
}

Write-Host ""
Write-Host "=== Results: $pass passed, $fail failed ==="
if ($fail -eq 0) {
    Write-Host "Next: put the card in the $Model device and confirm it boots straight"
    Write-Host "into that panel (no chooser screen)."
    Write-Host "Explorer will offer to 'Format' the knulli storage partitions - decline it."
}
exit $fail
