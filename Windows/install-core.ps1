[CmdletBinding()]
param([string]$ModelId, [switch]$CpuOnly)
$ErrorActionPreference = 'Stop'
$shared = Join-Path (Split-Path -Parent $PSScriptRoot) 'Shared'
$config = Join-Path $shared 'config'
$catalog = Get-Content (Join-Path $config 'models.json') -Raw | ConvertFrom-Json
$models = Join-Path $shared 'models'
$bin = Join-Path $shared 'bin'
$stage = Join-Path $shared ('.setup-' + [guid]::NewGuid().ToString('N'))
$release = 'b12855'

function Get-VerifiedFile($url, $hash, $dest) {
    if (-not $hash -or $hash.Length -ne 64) { throw "Missing SHA-256 for $dest" }
    if ((Test-Path -LiteralPath $dest) -and (Get-FileHash -LiteralPath $dest).Hash -eq $hash) { return }
    $tmp = Join-Path $stage ([guid]::NewGuid().ToString('N'))
    & curl.exe --fail --location --retry 2 --output $tmp $url
    if ($LASTEXITCODE -ne 0 -or (Get-FileHash -LiteralPath $tmp).Hash -ne $hash) {
        throw "Download or checksum failed for $dest."
    }
    Move-Item -LiteralPath $tmp -Destination $dest -Force
}

function Install-Engine($kind, $hash) {
    $dest = Join-Path $bin "$release-$kind"
    if (Test-Path (Join-Path $dest 'llama-server.exe')) { return }
    $name = "llama-$release-bin-win-$kind-x64.zip"
    $zip = Join-Path $stage $name
    Get-VerifiedFile "https://github.com/ggml-org/llama.cpp/releases/download/$release/$name" $hash $zip
    $unpack = Join-Path $stage $kind
    Expand-Archive -LiteralPath $zip -DestinationPath $unpack
    $server = @(Get-ChildItem $unpack -Recurse -File -Filter llama-server.exe)
    if ($server.Count -ne 1) { throw "Missing engine in $name" }
    Move-Item -LiteralPath $server[0].Directory.FullName -Destination $dest
}

function Read-CustomModel {
    $uri = [uri](Read-Host 'Hugging Face GGUF download URL')
    if ($uri.Scheme -ne 'https' -or $uri.Host -ne 'huggingface.co' -or
        $uri.AbsolutePath -notmatch '^/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/resolve/([^/]+)/(.+\.gguf)$') {
        throw 'Use a Hugging Face HTTPS /resolve/ URL for one GGUF file.'
    }
    $repo = $Matches[1]
    $revision = $Matches[2]
    $remoteFile = [uri]::UnescapeDataString($Matches[3])
    $meta = Invoke-RestMethod -Uri "https://huggingface.co/api/models/$repo/revision/${revision}?blobs=true"
    $entry = $meta.siblings | Where-Object { $_.rfilename -ceq $remoteFile }
    if (-not $entry.lfs.sha256) { throw 'The selected revision has no SHA-256 for that file.' }
    $id = Read-Host 'Short model name (letters, digits and hyphens)'
    if ($id -notmatch '^[a-zA-Z0-9][a-zA-Z0-9-]{0,63}$') { throw 'Invalid custom model name.' }
    $id = 'custom-' + $id.ToLowerInvariant()
    $prompt = Read-Host 'Optional system prompt'
    return [pscustomobject]@{ local=$id; file="$id.gguf"; name=$id; prompt=$prompt
        url=$uri.GetLeftPart([UriPartial]::Path).Replace("/resolve/$revision/", "/resolve/$($meta.sha)/")
        sha256=$entry.lfs.sha256 }
}

try {
    if (-not [Environment]::Is64BitOperatingSystem) { throw 'Windows x64 is required.' }
    New-Item -ItemType Directory -Force -Path $stage,$models,$bin | Out-Null
    $chosen = @()
    if ($ModelId) {
        $chosen = @($catalog.desktop_models | Where-Object { $_.local -eq $ModelId })
    } else {
        $catalog.desktop_models | ForEach-Object { Write-Host "[$($_.num)] $($_.name)" }
        $choice = Read-Host 'Enter model numbers separated by commas, all, or C for a custom Hugging Face GGUF (Enter for Qwen3.5-2B)'
        if (-not $choice) { $choice = '1' }
        if ($choice.Trim() -eq 'all') { $chosen = @($catalog.desktop_models) }
        else {
            foreach ($token in ($choice -split ',')) {
                $key = $token.Trim()
                if ($key -in 'c','custom') { $entry = Read-CustomModel }
                else { $entry = $catalog.desktop_models | Where-Object { [string]$_.num -eq $key } }
                if (-not $entry) { throw "Unknown model selection: $key" }
                $chosen += $entry
            }
        }
    }
    if (-not $chosen.Count) { throw 'Unknown model selection.' }
    $deps = Get-Content (Join-Path $config 'windows-dependencies.json') -Raw | ConvertFrom-Json
    $pythonDir = Join-Path $shared 'python-3.13.11'
    if (-not (Test-Path (Join-Path $pythonDir 'python.exe'))) {
        $work = Join-Path $stage 'interpreter'
        foreach ($dep in $deps) {
            $file = Join-Path $stage $dep.name
            Get-VerifiedFile $dep.url $dep.sha256 $file
            if ($dep.name -eq 'python.zip') {
                Expand-Archive -LiteralPath $file -DestinationPath $work
                Add-Content -LiteralPath (Join-Path $work 'python313._pth') -Value 'Lib/site-packages' -Encoding ASCII
            } else {
                & (Join-Path $work 'python.exe') -B -m zipfile -e $file (Join-Path $work 'Lib/site-packages')
                if ($LASTEXITCODE -ne 0) { throw "Failed to install $($dep.name)" }
            }
        }
        & (Join-Path $work 'python.exe') -B -c 'import pyreadstat, numpy'
        if ($LASTEXITCODE -ne 0) { throw 'The native SPSS reader could not load.' }
        Move-Item -LiteralPath $work -Destination $pythonDir
    }
    Install-Engine 'cpu' '1779f4a2536035a2e0e83d8c405705dc335e656962da28ad0e2696563c4d9959'
    if (-not $CpuOnly) {
        Install-Engine 'vulkan' '914ede435f4d4ef96879e72812df13cd2d92398a53643aea3489fde8d8d76efc'
    }
    foreach ($model in $chosen) {
        Get-VerifiedFile $model.url $model.sha256 (Join-Path $models $model.file)
        if ($model.local -like 'custom-*') {
            [IO.File]::WriteAllText((Join-Path $models ($model.local + '.json')), ($model | ConvertTo-Json))
        }
    }
    $vendor = Join-Path $shared 'vendor'
    New-Item -ItemType Directory -Force -Path $vendor | Out-Null
    (Get-Content (Join-Path $config 'ui-vendor-assets.json') -Raw | ConvertFrom-Json).assets | ForEach-Object {
        Get-VerifiedFile $_.url $_.sha256 (Join-Path $vendor $_.name)
    }
    [IO.File]::WriteAllText((Join-Path $models 'active.txt'), $chosen[0].local)
    Write-Host 'Ready. Start Windows/start-fast-chat.bat.'
} finally {
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
}
