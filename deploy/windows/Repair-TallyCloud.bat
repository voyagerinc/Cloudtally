<# :
@echo off
rem ======================================================================================
rem  Tally Cloud repair utility. Double-click it on the Tally Cloud server.
rem  It finds Tally Cloud (this folder, or C:\TallyCloud), keeps all data, and:
rem    - checks the program, Python and the settings file
rem    - starts PostgreSQL if it is stopped
rem    - shows the latest server errors (also when nobody can log in)
rem    - brings the database up to date with the program (the usual cause of ProgrammingError)
rem    - checks every table and column the program needs, then restarts Tally Cloud
rem  Optional:  Repair-TallyCloud.bat C12248DB     look up that error reference
rem             Repair-TallyCloud.bat /offline     do not reinstall Python packages (no internet)
rem  A report is written to the Tally Cloud folder: logs\repair-<date>.log
rem ======================================================================================
setlocal
set "TC_BAT=%~f0"
set "TC_ARGS=%*"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "iex ([IO.File]::ReadAllText($env:TC_BAT))"
exit /b %ERRORLEVEL%
#>
# ---- From here on PowerShell (the lines above are for cmd.exe; PowerShell reads them as a comment).
$ErrorActionPreference = "Stop"
$batFile = $env:TC_BAT
$words = @("$env:TC_ARGS" -split "\s+" | Where-Object { $_ })
$Elevated = $words -contains "/elevated"
$NoPause = $words -contains "/nopause"
$SkipPackages = $words -contains "/offline"
$InstallDir = ($words | Where-Object { $_ -like "/dir=*" } | Select-Object -First 1)
if ($InstallDir) { $InstallDir = $InstallDir.Substring(5).Trim('"') } else { $InstallDir = "" }
$Ref = ($words | Where-Object { $_ -notlike "/*" } | Select-Object -First 1)
if (-not $Ref) { $Ref = "" }
function Is-Admin {
  ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
}
function Looks-Installed($dir) {
  $dir -and (Test-Path (Join-Path $dir "venv\Scripts\python.exe")) -and (Test-Path (Join-Path $dir "app\backend\app\main.py"))
}

# ------------------------------------------------------------------ where Tally Cloud is
if (-not $InstallDir) {
  $here = Split-Path -Parent $batFile
  foreach ($d in @($here, (Split-Path -Parent $here), "C:\TallyCloud")) {
    if (Looks-Installed $d) { $InstallDir = $d; break }
  }
}
if (-not (Looks-Installed $InstallDir)) {
  Write-Host "Tally Cloud was not found." -ForegroundColor Red
  Write-Host "Unpack the repair utility into the Tally Cloud folder (the one with the 'app' and 'venv' folders,"
  Write-Host "usually C:\TallyCloud) and run Repair-TallyCloud.bat from there."
  if (-not $NoPause) { Read-Host "Press Enter to close" | Out-Null }
  exit 2
}
$InstallDir = (Resolve-Path $InstallDir).Path

# ------------------------------------------------------------------ administrator rights
if (-not (Is-Admin)) {
  if ($Elevated) { Write-Host "Administrator rights were refused." -ForegroundColor Red; exit 3 }
  if (-not $Ref) {
    Write-Host "Tally Cloud repair ($InstallDir)" -ForegroundColor Cyan
    $Ref = (Read-Host "Error ref shown on screen, e.g. C12248DB (or just press Enter)").Trim()
  }
  $argList = "/elevated `"/dir=$InstallDir`""
  if ($Ref) { $argList += " $Ref" }
  if ($SkipPackages) { $argList += " /offline" }
  Write-Host "Windows now asks to allow the repair: choose 'Yes'."
  try { Start-Process -FilePath $batFile -Verb RunAs -ArgumentList $argList }
  catch { Write-Host "The repair needs administrator rights: run it again and choose 'Yes' when Windows asks." -ForegroundColor Red
          if (-not $NoPause) { Read-Host "Press Enter to close" | Out-Null } }
  exit 0
}

$logs = Join-Path $InstallDir "logs"
New-Item -ItemType Directory -Force $logs | Out-Null
$logFile = Join-Path $logs ("repair-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".log")
Start-Transcript -Path $logFile | Out-Null

$py = Join-Path $InstallDir "venv\Scripts\python.exe"
$backend = Join-Path $InstallDir "app\backend"
$task = "Tally Cloud"
$port = (Get-Content (Join-Path $InstallDir "port.txt") -ErrorAction SilentlyContinue | Select-Object -First 1)
if (-not $port) { $port = 8080 }
$problems = New-Object System.Collections.Generic.List[string]
$fixed = New-Object System.Collections.Generic.List[string]

function Step($text) { Write-Host ""; Write-Host "==> $text" -ForegroundColor Cyan }
function Ok($text) { Write-Host "    OK   $text" -ForegroundColor Green }
function Warn($text) { Write-Host "    !!   $text" -ForegroundColor Yellow }
function Fixed($text) { Write-Host "    FIX  $text" -ForegroundColor Green; $fixed.Add($text) }
function Problem($text) { Write-Host "    XX   $text" -ForegroundColor Red; $problems.Add($text) }

# Runs Python in the program folder (where its settings file is) and returns its output lines.
# PowerShell 5 makes any stderr line an error: read them as text instead.
function Run-Py([string[]]$pyArgs) {
  Push-Location $backend
  $ErrorActionPreference = "Continue"
  try {
    $out = & $py @pyArgs 2>&1 | ForEach-Object { "$_" }
    $script:pyExit = $LASTEXITCODE
  } finally { $ErrorActionPreference = "Stop"; Pop-Location }
  return $out
}
# The database's migration state and any table or column the program needs that the database lacks.
$checkPy = @'
import json, os, sys
sys.path.insert(0, os.getcwd())
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
import app.models  # noqa: F401
from app.core.db import Base, engine
cfg = Config()
cfg.set_main_option("script_location", str(Path("migrations").resolve()))
out = {"head": ScriptDirectory.from_config(cfg).get_current_head(), "missing": []}
with engine.connect() as conn:
    insp = inspect(conn)
    out["managed"] = insp.has_table("alembic_version")
    out["current"] = MigrationContext.configure(conn).get_current_revision() if out["managed"] else None
    tables = set(insp.get_table_names())
    for t in Base.metadata.sorted_tables:
        if t.name not in tables:
            out["missing"].append(t.name)
            continue
        have = {c["name"] for c in insp.get_columns(t.name)}
        out["missing"] += [f"{t.name}.{c.name}" for c in t.columns if c.name not in have]
print("DBSTATE " + json.dumps(out))
'@
$checkFile = Join-Path $logs "repair-check.py"
Set-Content -Path $checkFile -Value $checkPy -Encoding UTF8
function Db-State {
  $out = Run-Py @($checkFile)
  $line = $out | Where-Object { $_ -like "DBSTATE *" } | Select-Object -Last 1
  if (-not $line) { $out | ForEach-Object { Write-Host "       $_" }; return $null }
  return ($line.Substring(8) | ConvertFrom-Json)
}
function Stop-App {
  Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
  Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.ExecutablePath -like "$InstallDir\venv\*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 2
}
function Healthy {
  for ($i = 0; $i -lt 45; $i++) {
    Start-Sleep -Seconds 2
    try { Invoke-RestMethod "http://127.0.0.1:$port/health" -TimeoutSec 3 | Out-Null; return $true } catch { }
  }
  return $false
}

try {
  Write-Host "Tally Cloud repair  -  $(Get-Date -Format s)  -  $InstallDir" -ForegroundColor White
  $version = (Get-Content (Join-Path $InstallDir "VERSION") -ErrorAction SilentlyContinue | Select-Object -First 1)
  $appVersion = (Select-String -Path (Join-Path $backend "app\__init__.py") -Pattern '__version__ = "([^"]+)"' |
                 Select-Object -First 1).Matches.Groups[1].Value

  # ---------------------------------------------------------------- 1. the installation
  Step "Installation"
  Ok "program version $appVersion (VERSION file: $version)"
  if ($version -and $appVersion -and $version.Trim() -ne $appVersion) {
    Set-Content (Join-Path $InstallDir "VERSION") $appVersion -Encoding ASCII
    Fixed "VERSION file said $version; set to $appVersion, the program actually installed"
  }
  $pyv = Run-Py @("--version")
  if ($script:pyExit -eq 0) { Ok "Python: $pyv" } else { Problem "Python in $InstallDir\venv does not run: $pyv" }

  # ---------------------------------------------------------------- 2. settings
  Step "Settings"
  $envSaved = Join-Path $InstallDir "secrets\tallycloud.env"
  $envApp = Join-Path $backend ".env"
  if (Test-Path $envSaved) {
    if (-not (Test-Path $envApp) -or ((Get-FileHash $envSaved).Hash -ne (Get-FileHash $envApp).Hash)) {
      Copy-Item $envSaved $envApp -Force
      Fixed "settings file put back in the program folder (from secrets\tallycloud.env)"
    } else { Ok "settings file in place" }
  } elseif (Test-Path $envApp) {
    Warn "secrets\tallycloud.env is missing; using the program folder's .env"
  } else {
    Problem "no settings file (secrets\tallycloud.env): run run.bat from the installation package to set it up again"
  }

  # ---------------------------------------------------------------- 3. PostgreSQL
  Step "PostgreSQL"
  $pgs = @(Get-Service -ErrorAction SilentlyContinue | Where-Object { $_.Name -like "postgresql*" })
  if (-not $pgs) { Warn "no PostgreSQL service found on this computer (the database may be on another one)" }
  foreach ($s in $pgs) {
    if ($s.Status -eq "Running") { Ok "$($s.Name) is running" }
    else {
      try { Start-Service $s.Name; Fixed "$($s.Name) was $($s.Status); started it" }
      catch { Problem "$($s.Name) does not start: $($_.Exception.Message)" }
    }
  }

  # ---------------------------------------------------------------- 4. recent errors
  Step "Latest server errors (Admin > Error log)"
  $errFile = Join-Path $backend "logs\errors.log"
  if (Test-Path $errFile) {
    $errs = @(Get-Content $errFile -Encoding UTF8 | ForEach-Object { try { $_ | ConvertFrom-Json } catch { } })
    $show = if ($Ref) { @($errs | Where-Object { $_.ref -eq $Ref.Trim().ToUpper() }) } else { @($errs | Select-Object -Last 5) }
    if ($Ref -and -not $show) { Warn "no error with reference $Ref in $errFile" }
    foreach ($e in $show) {
      Write-Host "    $($e.ref)  $($e.at)  $($e.method) $($e.path)  user: $($e.user)" -ForegroundColor Yellow
      Write-Host "         $($e.error): $(($e.message -split "`n")[0])"
    }
    if (-not $errs) { Ok "no errors recorded" }
  } else { Ok "no errors recorded" }

  # ---------------------------------------------------------------- 5. the database against the program
  Step "Database"
  $before = Db-State
  if (-not $before) {
    Problem "could not open the database (see the lines above): check PostgreSQL and the settings file"
  } else {
    Ok "database version $($before.current), program needs $($before.head)"
    if ($before.missing.Count) { Warn ("missing in the database: " + ($before.missing -join ", ")) }
    Write-Host "    stopping Tally Cloud for the repair ..."
    Stop-App
    if (-not $SkipPackages) {
      Write-Host "    checking Python packages ..."
      $pip = Run-Py @("-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", (Join-Path $backend "requirements.txt"))
      if ($script:pyExit -eq 0) { Ok "Python packages complete" }
      else { $pip | Select-Object -Last 5 | ForEach-Object { Write-Host "       $_" }
             Warn "could not check the Python packages (no internet?); carrying on" }
    }
    Write-Host "    updating the database ..."
    $up = Run-Py @("-m", "app.cli", "init-db")
    $up | Where-Object { $_ -notmatch "^INFO" } | Select-Object -Last 15 | ForEach-Object { Write-Host "       $_" }
    if ($script:pyExit -ne 0) { Problem "updating the database failed (see the lines above)" }
    $after = Db-State
    if ($after) {
      if ($after.current -ne $after.head) { Problem "database is at $($after.current), the program needs $($after.head)" }
      elseif ($before.current -ne $after.current) { Fixed "database updated from $($before.current) to $($after.current)" }
      else { Ok "database is up to date ($($after.current))" }
      if ($after.missing.Count) { Problem ("still missing in the database: " + ($after.missing -join ", ")) }
      else { Ok "every table and column the program needs is there" }
    }
  }

  # ---------------------------------------------------------------- 6. start
  Step "Starting Tally Cloud"
  if (-not (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue)) {
    Problem "the '$task' task is missing: run run.bat from the installation package to set it up again"
  } else {
    Stop-App
    Start-ScheduledTask -TaskName $task
    if (Healthy) { Ok "Tally Cloud answers on http://localhost:$port" }
    else {
      Problem "Tally Cloud did not start within 90 seconds"
      $tl = Join-Path $logs "tallycloud.log"
      if (Test-Path $tl) { Get-Content $tl -Tail 20 | ForEach-Object { Write-Host "       $_" } }
    }
  }
} catch {
  Problem "the repair stopped: $($_.Exception.Message)"
} finally {
  Remove-Item $checkFile -ErrorAction SilentlyContinue
  Write-Host ""
  if ($fixed.Count) { Write-Host "Repaired:" -ForegroundColor Green; $fixed | ForEach-Object { Write-Host "  - $_" } }
  if ($problems.Count) {
    Write-Host "Not solved:" -ForegroundColor Red; $problems | ForEach-Object { Write-Host "  - $_" }
    Write-Host "Send this file to Voyager: $logFile" -ForegroundColor Yellow
  } else {
    Write-Host "Tally Cloud is working. Log in again in the browser." -ForegroundColor Green
    Write-Host "(Details: $logFile)"
  }
  Stop-Transcript | Out-Null
}
if (-not $NoPause) { Read-Host "Press Enter to close" | Out-Null }
if ($problems.Count) { exit 1 } else { exit 0 }
