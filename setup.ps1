# One-click Windows 10/11 installer for J.A.R.V.I.S. Desktop HUD
[CmdletBinding()]
param(
    [string]$OpenJarvisDir = "",
    [switch]$SkipModelWarmup,
    [switch]$SkipShortcut
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

Write-Host "=== J.A.R.V.I.S. Desktop HUD Setup (Windows 10/11) ===" -ForegroundColor Cyan

# 1. Verify Python 3.11 - 3.13
$PythonCmd = $null
foreach ($cand in @("py -3.13", "py -3.12", "py -3.11", "python")) {
    try {
        $ver = Invoke-Expression "$cand -c `"import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')`"" 2>$null
        if ($ver -match "^3\.(11|12|13)$") {
            $PythonCmd = $cand
            Write-Host "Found Python $ver via '$cand'" -ForegroundColor Green
            break
        }
    } catch { }
}
if (-not $PythonCmd) {
    throw "Python 3.11, 3.12, or 3.13 is required (numpy 2.2 has no Windows cp314 wheel). Install Python 3.13 from https://www.python.org/downloads/ and re-run setup.ps1."
}

# 2. Verify git
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "git is required to clone OpenJarvis. Install Git for Windows and re-run setup.ps1."
}

# 3. Create local .venv
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "Creating virtual environment at $VenvDir ..."
    Invoke-Expression "$PythonCmd -m venv `"$VenvDir`""
}

# 4. Obtain OpenJarvis backend
$OjDir = if ($OpenJarvisDir) { (Resolve-Path $OpenJarvisDir).Path } else { Join-Path $RepoRoot ".openjarvis_src" }
if (-not (Test-Path (Join-Path $OjDir "pyproject.toml"))) {
    Write-Host "Cloning OpenJarvis into $OjDir ..."
    git clone --depth 1 https://github.com/open-jarvis/OpenJarvis.git "$OjDir"
}

$PatchFile = Join-Path $RepoRoot "openjarvis_windows_safety.patch"
if ((Test-Path $PatchFile) -and (-not $OpenJarvisDir)) {
    $null = git -C "$OjDir" apply --check "$PatchFile" 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-Host "Applying Windows shell-safety patch to OpenJarvis ..."
        git -C "$OjDir" apply "$PatchFile"
    } else {
        Write-Host "Note: OpenJarvis safety patch already applied or upstream diverged; skipping patch." -ForegroundColor Yellow
    }
}

# 5. Install OpenJarvis + J.A.R.V.I.S. dependencies (prefers uv if installed)
if (Get-Command uv -ErrorAction SilentlyContinue) {
    Write-Host "Installing dependencies with uv ..."
    uv pip install --python "$VenvPy" -e "$OjDir" -r (Join-Path $RepoRoot "requirements.txt")
} else {
    Write-Host "Installing dependencies with pip ..."
    & $VenvPy -m pip install --upgrade pip
    & $VenvPy -m pip install -e "$OjDir" -r (Join-Path $RepoRoot "requirements.txt")
}

# 6. Seed default ~/.openjarvis config & safe SOUL.md if missing
$UserOjDir = Join-Path $env:USERPROFILE ".openjarvis"
New-Item -ItemType Directory -Force -Path $UserOjDir | Out-Null
foreach ($fname in @("config.toml", "SOUL.md")) {
    $dst = Join-Path $UserOjDir $fname
    $src = Join-Path $RepoRoot $fname
    if ((Test-Path $src) -and (-not (Test-Path $dst))) {
        Copy-Item $src $dst
        Write-Host "Seeded $dst"
    }
}

# 7. Ensure .env exists (never logs/echoes secret)
$EnvFile = Join-Path $RepoRoot ".env"
if (-not (Test-Path $EnvFile)) {
    Copy-Item (Join-Path $RepoRoot ".env.example") $EnvFile
    Write-Host "Created .env — add your GEMINI_API_KEY (or enter it in the first-run popup)." -ForegroundColor Yellow
}

# 8. Pre-download STT, wake-word, and Kokoro TTS models visibly
if (-not $SkipModelWarmup) {
    Write-Host "Pre-downloading Whisper, OpenWakeWord, and Kokoro TTS models (first run only) ..." -ForegroundColor Cyan
    & $VenvPy -c @"
import openwakeword
from faster_whisper import WhisperModel
from openjarvis.speech._tts_discovery import get_tts_backend

print('1/3 Downloading OpenWakeWord hey_jarvis...')
openwakeword.utils.download_models(['hey_jarvis'])

print('2/3 Downloading faster-whisper base...')
WhisperModel('base', device='cpu', compute_type='int8')

print('3/3 Downloading Kokoro-82M (bm_george)...')
tts = get_tts_backend('kokoro')
if tts is not None:
    tts.synthesize('J.A.R.V.I.S. ready.', voice_id='bm_george', speed=1.05)
print('All models ready.')
"@
}

# 9. Create Desktop shortcut pointing dynamically to launch.bat
if (-not $SkipShortcut) {
    $Desktop = [Environment]::GetFolderPath("Desktop")
    $LnkPath = Join-Path $Desktop "J.A.R.V.I.S. Command Center.lnk"
    $Wsh = New-Object -ComObject WScript.Shell
    $Sc = $Wsh.CreateShortcut($LnkPath)
    $Sc.TargetPath = Join-Path $RepoRoot "launch.bat"
    $Sc.Arguments = "--command-center"
    $Sc.WorkingDirectory = $RepoRoot
    $Sc.Save()
    Write-Host "Created shortcut: $LnkPath" -ForegroundColor Green
}

Write-Host ""
Write-Host "Setup complete! Launch anytime via launch.bat (floating orb) or launch.bat --command-center" -ForegroundColor Green
