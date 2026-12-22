# Runs Manifest Pressure from its container on Windows. Started by manifest-pressure.bat.
#   manifest-pressure.bat                             the menu
#   manifest-pressure.bat film.mp4 --v9               compress a file (or drop the file on the .bat)
#   manifest-pressure.bat mfpcut film.mp4             any other command of the tool
#   manifest-pressure.bat update                      build it again with the newest yt-dlp
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}  # Arabic names in the messages
$image = 'manifest-pressure:8.6.0'
$here = $PSScriptRoot
$rest = @($args)

function Stop-Run([int]$code) {
    # A window opened by a double-click or a dropped file closes at once: keep the last lines readable.
    $me = Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
    $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($me.ParentProcessId)"
    if ($parent.CommandLine -match '^\S*cmd(\.exe)?"?\s+/c\s' -and -not [Console]::IsInputRedirected) {
        Write-Host 'Press Enter to close this window.'; [Console]::ReadLine() | Out-Null
    }
    exit $code
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host '[ERROR] Docker Desktop is not installed: https://docs.docker.com/get-docker/'; Stop-Run 1
}
$memory = docker info --format '{{.MemTotal}}' 2>$null
if ($LASTEXITCODE -ne 0) { Write-Host '[ERROR] Docker Desktop is not running. Start it, wait until it is ready, then try again.'; Stop-Run 1 }

if ($rest.Count -gt 0 -and $rest[0] -eq 'update') {
    docker build --pull --no-cache -t $image $here; Stop-Run $LASTEXITCODE
}
docker image inspect $image 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    $arch = 'amd64'; if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { $arch = 'arm64' }
    $archive = Join-Path $here "manifest-pressure-image-$arch.tar.gz"
    if (Test-Path -LiteralPath $archive) { Write-Host 'Loading the ready-made image (first run only)...'; docker load -i $archive }
    else { Write-Host 'Building the image (first run only, needs the internet)...'; docker build -t $image $here }
    if ($LASTEXITCODE -ne 0) { Stop-Run $LASTEXITCODE }
}

if ([long]$memory -lt 3500000000) { Write-Host "[WARNING] Docker has less than 4 GB of memory: 1080p films are slow and may stop with 'Out of memory'. Finished parts are kept; run the same command again, or give Docker more memory." }

$base = $env:MANIFEST_PRESSURE_DIR
if (-not $base) { $base = Join-Path $env:USERPROFILE 'Desktop' }
$inputs = Join-Path $base 'ManifestPressure_Inputs'
$results = Join-Path $base 'ManifestPressure_Results'
[IO.Directory]::CreateDirectory($inputs) | Out-Null
[IO.Directory]::CreateDirectory($results) | Out-Null

$tool = 'mfpc'
if ($rest.Count -gt 0 -and @('mfpc', 'mfpp', 'mfpv', 'mfpcut', 'manifestplayer', 'startmf') -contains $rest[0]) {
    $tool = $rest[0]; $rest = @($rest | Select-Object -Skip 1)
}
# These two write next to the file they are given; the others must never be able to change it.
$mode = ':ro'; if (@('mfpcut', 'manifestplayer') -contains $tool) { $mode = '' }

$opts = @('--rm', '--init', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
    '-v', 'manifest-pressure-state:/data/.manifest_pressure',
    '-v', "${inputs}:/data/Desktop/ManifestPressure_Inputs",
    '-v', "${results}:/data/Desktop/ManifestPressure_Results")
if (-not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected) { $opts += '-it' }
# On Windows Docker can hand in the graphics processor of NVIDIA only. (Installed on the device itself, the tool uses any.)
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    docker run --rm --gpus all $image true 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { $opts += @('--gpus', 'all') }
}

$toolArgs = @(); $n = 0
foreach ($a in $rest) {
    if ($a -and (Test-Path -LiteralPath $a)) {
        # The container sees only the folders it is handed, so a path becomes a mounted one.
        $item = Get-Item -LiteralPath $a -Force
        if ($item.PSIsContainer) { $dir = $item.FullName; $target = "/input/$n/$($item.Name)"; $toolArgs += $target }
        else { $dir = $item.DirectoryName; $target = "/input/$n"; $toolArgs += "$target/$($item.Name)" }
        $opts += @('-v', "${dir}:$target$mode"); $n++
    } else { $toolArgs += $a }
}

docker run @opts $image $tool @toolArgs
$status = $LASTEXITCODE
Write-Host "Results folder on this device: $results"
Stop-Run $status
