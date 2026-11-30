# Incident Engine - PowerShell developer entrypoints.
#
# The Makefile is the canonical interface (CI, Linux, recruiters). This is the
# Windows equivalent, for machines without `make`.
#
#   .\scripts\dev.ps1 test
#   .\scripts\dev.ps1 install
#   .\scripts\dev.ps1 dev

[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('help', 'install', 'up', 'down', 'dev', 'worker', 'probe-once',
        'dead-letters', 'migrate', 'migrate-down',
        'partitions', 'key', 'test', 'test-unit', 'test-integration', 'lint',
        'fmt', 'typecheck', 'check', 'smoke', 'clean')]
    [string]$Task = 'help',

    # Used by: key -Name <label>
    [string]$Name = 'local-dev'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root '.venv\Scripts\python.exe'
$venvExists = Test-Path $python

function Invoke-Python {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    if (-not $venvExists) {
        throw 'No .venv found. Run: .\scripts\dev.ps1 install'
    }
    & $python @Arguments
}

switch ($Task) {
    'help' {
        Write-Host ''
        Write-Host 'Incident Engine - available tasks' -ForegroundColor Cyan
        Write-Host ''
        $tasks = @(
            @('install',            'Create .venv and install the package with dev extras'),
            @('up',                 'Start Postgres + Redis via docker compose'),
            @('down',               'Stop the local stack (keeps data)'),
            @('dev',                'Run the API with autoreload on :8000'),
            @('worker',             'Run the scheduler/prober worker'),
            @('probe-once',         'Run exactly one worker batch and exit'),
            @('dead-letters',       'List probes that exhausted their retries'),
            @('migrate',            'Apply migrations to head'),
            @('migrate-down',       'Roll back one migration'),
            @('partitions',         'Ensure the rolling partition window'),
            @('key',                'Mint an API key (use -Name <label>)'),
            @('test',               'Run the full test suite'),
            @('test-unit',          'Unit tier only (no database)'),
            @('test-integration',   'Integration tier only'),
            @('lint',               'Ruff lint'),
            @('fmt',                'Ruff format + autofix'),
            @('typecheck',          'Mypy --strict'),
            @('check',              'lint + typecheck + test'),
            @('smoke',              'End-to-end smoke test (real server + Postgres)'),
            @('clean',              'Remove caches and build artifacts')
        )
        foreach ($t in $tasks) {
            Write-Host ("  {0,-18} {1}" -f $t[0], $t[1])
        }
        Write-Host ''
    }

    'install' {
        if (-not $venvExists) {
            python -m venv .venv
        }
        & $python -m pip install --upgrade pip
        & $python -m pip install -e '.[dev,pg]'
    }

    'up'      { docker compose up -d postgres redis }
    'down'    { docker compose down }
    'dev'     { Invoke-Python -m uvicorn incident_engine.main:app --reload --port 8000 }
    'worker'  { Invoke-Python -m incident_engine.worker }
    'probe-once'   { Invoke-Python -m incident_engine.cli probe-once --limit 5 }
    'dead-letters' { Invoke-Python -m incident_engine.cli dead-letters }
    'migrate' { Invoke-Python -m alembic upgrade head }
    'migrate-down' { Invoke-Python -m alembic downgrade -1 }
    'partitions'   { Invoke-Python -m incident_engine.cli ensure-partitions }
    'key'     { Invoke-Python -m incident_engine.cli create-key --name $Name }

    'test'              { Invoke-Python -m pytest }
    'test-unit'         { Invoke-Python -m pytest tests/test_partitions.py tests/test_detection.py tests/test_security.py tests/test_config.py -q }
    'test-integration'  { Invoke-Python -m pytest -m integration -q }

    'lint'      { Invoke-Python -m ruff check src tests migrations scripts }
    'fmt'       { Invoke-Python -m ruff format src tests migrations scripts; Invoke-Python -m ruff check --fix src tests migrations scripts }
    'typecheck' { Invoke-Python -m mypy }
    'smoke'     { Invoke-Python scripts/smoke_test.py }

    'check' {
        Invoke-Python -m ruff check src tests migrations scripts
        Invoke-Python -m mypy
        Invoke-Python -m pytest -q
    }

    'clean' {
        foreach ($path in @('.pytest_cache', '.ruff_cache', '.mypy_cache', 'htmlcov', '.coverage', 'dist', 'build')) {
            if (Test-Path $path) { Remove-Item -Recurse -Force $path }
        }
        Get-ChildItem -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue |
            ForEach-Object { Remove-Item -Recurse -Force $_.FullName }
        Write-Host 'Cleaned.'
    }
}