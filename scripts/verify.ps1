[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $repoRoot '.venv\Scripts\python.exe'
$tempRoot = Join-Path $repoRoot '.verify-tmp'
$runTemp = Join-Path $tempRoot ('local-' + [guid]::NewGuid().ToString('N'))

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Required project interpreter not found: $python"
}

$version = & $python --version
if ($LASTEXITCODE -ne 0 -or $version -ne 'Python 3.12.10') {
    throw "Expected project Python 3.12.10; got '$version'."
}

New-Item -ItemType Directory -Path (Join-Path $runTemp 'pytest') -Force | Out-Null
Push-Location $repoRoot
try {
    & $python -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'Python dependency integrity check failed.' }

    & $python -m pytest backend\tests -q --basetemp (Join-Path $runTemp 'pytest') -p no:cacheprovider
    if ($LASTEXITCODE -ne 0) { throw 'Backend test suite failed.' }

    Push-Location (Join-Path $repoRoot 'frontend')
    try {
        & npm.cmd test
        if ($LASTEXITCODE -ne 0) { throw 'Frontend tests failed.' }

        & npm.cmd run build
        if ($LASTEXITCODE -ne 0) { throw 'Frontend production build failed.' }
    }
    finally {
        Pop-Location
    }
}
finally {
    Pop-Location
    $resolvedTemp = [System.IO.Path]::GetFullPath($runTemp)
    $resolvedRoot = [System.IO.Path]::GetFullPath($tempRoot) + [System.IO.Path]::DirectorySeparatorChar
    if ($resolvedTemp.StartsWith($resolvedRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -LiteralPath $resolvedTemp -Recurse -Force -ErrorAction SilentlyContinue
    }
}
