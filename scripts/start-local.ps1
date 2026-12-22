param(
    [ValidateSet('frontend', 'backend', 'embedding')]
    [string]$Service = 'frontend',
    [string]$EmbeddingPython = $env:BGE_PYTHON,
    [string]$ModelPath = $env:BGE_MODEL_PATH,
    [ValidateSet('cpu', 'cuda')]
    [string]$EmbeddingDevice = 'cpu'
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
Push-Location $projectRoot
try {
    # 保留外部网关代理，只让本机服务直连。
    $previousNoProxy = $env:NO_PROXY
    $env:NO_PROXY = (@($env:NO_PROXY, '127.0.0.1', 'localhost', '::1','embedding','qdrant','redis') | Where-Object { $_ }) -join ','
    # 分别在两个终端启动，Ctrl+C 停止；仅监听本机地址。
    if ($Service -eq 'backend') {
        $python = Join-Path $projectRoot '.venv/Scripts/python.exe'
        if (!(Test-Path $python)) { throw '请先安装后端依赖，参见 README.md。' }
        & $python -c "from app.infrastructure.settings import load_settings; load_settings()"
        if ($LASTEXITCODE -ne 0) { throw '后端配置检查失败，请检查 .env（不要使用占位密钥）。' }
        & $python -m uvicorn app.presentation.server:app --host 127.0.0.1 --port 8000 --workers 1
    } elseif ($Service -eq 'embedding') {
        if (Test-Path -LiteralPath '.env') {
            foreach ($line in (Get-Content -LiteralPath '.env' -Encoding UTF8)) {
                if (!$ModelPath -and $line -match '^\s*BGE_MODEL_PATH\s*=\s*(.+)$') { $ModelPath = $Matches[1].Trim().Trim('"', "'") }
                if (!$EmbeddingPython -and $line -match '^\s*BGE_PYTHON\s*=\s*(.+)$') { $EmbeddingPython = $Matches[1].Trim().Trim('"', "'") }
            }
        }
        if (!$EmbeddingPython) { $EmbeddingPython = Join-Path $projectRoot '.venv\Scripts\python.exe' }
        if (!$ModelPath) { $ModelPath = Join-Path $projectRoot 'models\bge-m3' }
        if (!(Test-Path -LiteralPath (Join-Path $ModelPath 'config.json') -PathType Leaf)) { throw '请设置 BGE_MODEL_PATH 指向含 config.json 的 BGE-M3 权重目录。' }
        if (!(Test-Path -LiteralPath $EmbeddingPython -PathType Leaf)) { throw '请设置 BGE_PYTHON 指向已安装 sentence-transformers 的 Python。' }
        & $EmbeddingPython -m scripts.bge_m3_server --model-path $ModelPath --port 8001 --device $EmbeddingDevice
    } else {
        & npm.cmd --prefix frontend run dev -- --host 127.0.0.1 --port 5173 --strictPort
    }
    $serviceExitCode = $LASTEXITCODE
} finally {
    $env:NO_PROXY = $previousNoProxy
    Pop-Location
}
exit $serviceExitCode
