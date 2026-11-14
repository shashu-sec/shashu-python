# SHASHU Python SDK public-release gate. Exit non-zero on any failure.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Find-Gitleaks {
    $cmd = Get-Command gitleaks -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($hint in @(
        "$env:TEMP\gitleaks\gitleaks.exe",
        "C:\Users\sathi\AppData\Local\Temp\gitleaks\gitleaks.exe",
        "D:\Trustgate\_agent\det-hardening-data\streamBCD\tools\gitleaks\bin\gitleaks.exe"
    )) {
        if (Test-Path $hint) { return $hint }
    }
    throw "gitleaks not found"
}

$py = "py"
Write-Host "== ruff check =="
& $py -3.13 -m ruff check .
if ($LASTEXITCODE -ne 0) { throw "ruff check" }

Write-Host "== ruff format --check =="
& $py -3.13 -m ruff format --check .
if ($LASTEXITCODE -ne 0) { throw "ruff format --check" }

Write-Host "== mypy src/shashu =="
& $py -3.13 -m mypy src/shashu
if ($LASTEXITCODE -ne 0) { throw "mypy" }

Write-Host "== pytest =="
& $py -3.13 -m pytest tests/ -q
if ($LASTEXITCODE -ne 0) { throw "pytest" }

Write-Host "== build + twine check =="
if (Test-Path dist) { Remove-Item -Recurse -Force dist }
& $py -3.13 -m build
if ($LASTEXITCODE -ne 0) { throw "build" }
& $py -3.13 -m twine check dist/*
if ($LASTEXITCODE -ne 0) { throw "twine check" }

Write-Host "== package contents =="
$sdist = Get-ChildItem dist\*.tar.gz | Select-Object -First 1
$wheel = Get-ChildItem dist\*.whl | Select-Object -First 1
if (-not $sdist -or -not $wheel) { throw "missing sdist or wheel" }
$listing = & $py -3.13 -c @"
import tarfile, zipfile, sys
from pathlib import Path
root = Path('.')
hits = []
for p in Path('dist').glob('*.tar.gz'):
    with tarfile.open(p) as t:
        for m in t.getmembers():
            n = m.name.replace('\\','/')
            if '/_internal/' in n or n.endswith('_internal') or 'IDENTITY-' in n:
                hits.append(n)
            if n.lower().endswith(('.pem','.env','.pypirc')):
                hits.append(n)
for p in Path('dist').glob('*.whl'):
    with zipfile.ZipFile(p) as z:
        for n in z.namelist():
            if '/_internal/' in n or 'IDENTITY-' in n:
                hits.append(n)
if hits:
    print('FORBIDDEN', *hits, sep='\n')
    sys.exit(1)
print('package contents ok')
"@
if ($LASTEXITCODE -ne 0) { throw "package contents" }

Write-Host "== pip-audit (runtime deps only) =="
$req = Join-Path $env:TEMP "shashu-runtime-reqs.txt"
Set-Content -Path $req -Value "httpx>=0.24.0`nopenai>=1.0.0" -Encoding ascii
& $py -3.13 -m pip_audit -r $req
$auditExit = $LASTEXITCODE
Remove-Item -Force $req -ErrorAction SilentlyContinue
if ($auditExit -ne 0) { throw "pip-audit" }

Write-Host "== gitleaks =="
$gitleaks = Find-Gitleaks
& $gitleaks detect --no-git --source $Root --redact
if ($LASTEXITCODE -ne 0) { throw "gitleaks" }

Write-Host "ALL CHECKS PASSED"
