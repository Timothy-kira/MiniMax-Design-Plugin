# Windows out-of-the-box bootstrap installer for MiniMax Design Plugin.
# Auto-installs standalone uv if missing, then runs install.py using uv's standalone managed Python 3.12.
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$InstallerArgs
)

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Find-Uv {
    $candidates = @(
        (Get-Command uv -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
        (Join-Path $env:USERPROFILE '.local\bin\uv.exe'),
        (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe'),
        (Join-Path $env:LOCALAPPDATA 'uv\uv.exe')
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) {
            return $c
        }
    }
    return $null
}

$uvBin = Find-Uv
if (-not $uvBin) {
    Write-Host '[minimax-design] uv not found; installing standalone uv...' -ForegroundColor Cyan
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:PATH"
    $uvBin = Find-Uv
    if (-not $uvBin) {
        throw 'uv installation finished but uv.exe was not found in PATH or ~/.local/bin.'
    }
}

Write-Host "[minimax-design] Using uv: $uvBin (managed standalone Python 3.12)" -ForegroundColor Cyan
$env:UV_PYTHON_PREFERENCE = 'only-managed'
$installPy = Join-Path $ScriptDir 'install.py'
& $uvBin run --no-project --python 3.12 --python-preference only-managed python -X utf8 -B $installPy @InstallerArgs
exit $LASTEXITCODE
