[CmdletBinding()]
param(
    [string]$PythonExe = "D:\Projects\mod-translation-qa\.venv\Scripts\python.exe"
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$outputRoot = Join-Path $repoRoot "dist"
$bundleRoot = Join-Path $outputRoot "vegas-translate"
$workRoot = Join-Path $repoRoot "build\pyinstaller"

if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    $PythonExe = (Get-Command python).Source
}

if (Test-Path -LiteralPath $bundleRoot) {
    $rootPrefix = [System.IO.Path]::GetFullPath($repoRoot).TrimEnd("\") + "\"
    $resolvedBundleRoot = [System.IO.Path]::GetFullPath($bundleRoot)
    if (-not $resolvedBundleRoot.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove a build output outside the repository: $resolvedBundleRoot"
    }
    Remove-Item -LiteralPath $resolvedBundleRoot -Recurse -Force
}

New-Item -ItemType Directory -Path $workRoot -Force | Out-Null

$arguments = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onedir",
    "--console",
    "--name", "vegas-translate",
    "--paths", $repoRoot,
    "--hidden-import", "eet_tool",
    "--collect-submodules", "translator",
    "--distpath", $outputRoot,
    "--workpath", $workRoot,
    "--specpath", $workRoot,
    (Join-Path $PSScriptRoot "launcher.py")
)

& $PythonExe @arguments
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$dataSrc = Join-Path $repoRoot "data"
$dataDst = Join-Path $bundleRoot "data"
if (Test-Path -LiteralPath $dataSrc -PathType Container) {
    New-Item -ItemType Directory -Path $dataDst -Force | Out-Null
    Get-ChildItem -LiteralPath $dataSrc -File | Where-Object { $_.Extension -in ".sqlite", ".gz" } | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $dataDst $_.Name) -Force
    }
}

Write-Output "Portable CLI created: $(Join-Path $bundleRoot 'vegas-translate.exe')"
