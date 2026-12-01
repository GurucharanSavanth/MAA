$ErrorActionPreference = 'Stop'
$shared = Join-Path (Split-Path -Parent $PSScriptRoot) 'Shared'
$installed = @('bin/b12855-cpu','bin/b12855-vulkan','bin/native-b12855-cpu','bin/native-b12855-vulkan','python-3.13.11','vendor','models/active.txt')
$catalog = Get-Content (Join-Path $shared 'config/models.json') -Raw | ConvertFrom-Json
$installed += @($catalog.desktop_models | ForEach-Object { 'models/' + $_.file })
if ((Read-Host 'Remove downloaded runtime, UI assets and catalog model files? Type REMOVE to proceed') -cne 'REMOVE') { return }
foreach ($item in $installed) {
    $path = Join-Path $shared $item
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
}
