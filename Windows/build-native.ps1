[CmdletBinding()]
param([switch]$Vulkan)
$ErrorActionPreference = 'Stop'
$shared = Join-Path (Split-Path -Parent $PSScriptRoot) 'Shared'
$variant = if ($Vulkan) { 'vulkan' } else { 'cpu' }
$dest = Join-Path $shared "bin/native-b12855-$variant"
if (Test-Path $dest) { throw "A native build already exists at $dest. Move it before rebuilding." }
$work = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
try {
    & git clone --branch b12855 --depth 1 https://github.com/ggml-org/llama.cpp.git $work
    if ($LASTEXITCODE -ne 0) { throw 'Source checkout failed.' }
    $commit = & git -C $work rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $commit -ne '9a278b02b83d476d7c9758c8c91e32392f896e66') { throw 'Unexpected llama.cpp revision.' }
    $build = Join-Path $work 'build-local'
    $gpu = if ($Vulkan) { 'ON' } else { 'OFF' }
    & cmake -S $work -B $build -G 'Visual Studio 17 2022' -A x64 -DGGML_NATIVE=ON "-DGGML_VULKAN=$gpu" -DLLAMA_BUILD_SERVER=ON -DLLAMA_BUILD_TESTS=OFF
    if ($LASTEXITCODE -ne 0) { throw 'CMake configuration failed.' }
    & cmake --build $build --config Release --target llama-server --parallel
    if ($LASTEXITCODE -ne 0) { throw 'Native compilation failed.' }
    $out = Join-Path $build 'bin/Release'
    & (Join-Path $out 'llama-server.exe') --version
    if ($LASTEXITCODE -ne 0) { throw 'Built engine could not load.' }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
    Move-Item -LiteralPath $out -Destination $dest
} finally {
    if (Test-Path $work) { Remove-Item -LiteralPath $work -Recurse -Force }
}
