# 用独立进程运行本脚本。密钥只在当前终端和子进程中生效。
[CmdletBinding()]
param([switch]$RestartPreview, [switch]$CheckOnly)

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.venv\Scripts\python.exe'
$preview = Join-Path $root 'tmp\rsi-preview-20261220\start.ps1'

function Get-GlobexPreviewListener {
    # 只识别本工程专用预览的单进程 uvicorn，绝不按端口直接结束其他应用。
    $listener = @(Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -eq 8000 })
    if (!$listener.Count) { return }
    if ($listener.Count -ne 1 -or $listener[0].LocalAddress -ne '127.0.0.1') {
        throw '8000 端口由其他服务占用，请先手动检查。'
    }
    $serverId = $listener[0].OwningProcess
    $server = Get-Process -Id $serverId
    $info = Get-CimInstance Win32_Process -Filter "ProcessId=$serverId"
    $launcher = Get-CimInstance Win32_Process -Filter "ProcessId=$($info.ParentProcessId)"
    $expected = ' -m uvicorn app.presentation.server:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log --app-dir tmp/rsi-preview-20261220 --env-file .env'
    if ($launcher.ExecutablePath -ne $python -or $launcher.CommandLine -ne ('"' + $python + '"' + $expected) -or
        $info.Name -ne 'python.exe' -or $info.CommandLine -ne ('"' + $info.ExecutablePath + '"' + $expected)) {
        throw '无法确认是当前工程的预览进程，已取消重启。'
    }
    return $server
}

if ($RestartPreview -and (!(Test-Path -LiteralPath $preview) -or
    !(Test-Path -LiteralPath (Join-Path $root 'tmp\preview-20261219-130602\accounts.db')))) {
    throw '找不到当前预览环境。普通后端请去掉 -RestartPreview。'
}
$key = $env:LLM_GATEWAY_BACKUP_API_KEY
if (!$key) { $key = $env:OPENAI_API_KEY }
if (!$key) {
    $secureKey = Read-Host '请输入独立的 OpenAI API Key（隐藏输入，仅本次有效）' -AsSecureString
    try { $key = [System.Net.NetworkCredential]::new('', $secureKey).Password }
    finally { $secureKey.Dispose() }
}
if ($key -notmatch '^sk-[A-Za-z0-9_-]{16,}$') { throw 'OpenAI API Key 格式有误，未启动服务。' }
$options = @{
    LLM_GATEWAY_HA_ENABLED = '1'
    LLM_GATEWAY_BACKUP_URL = 'https://api.openai.com/v1'
    LLM_GATEWAY_BACKUP_MODEL = 'gpt-5.4-mini'
    LLM_GATEWAY_BACKUP_API_KEY = $key
    LLM_GATEWAY_BACKUP_CONTEXT_SIZE = '128000'
    LLM_GATEWAY_FAILURE_THRESHOLD = '1'
    LLM_GATEWAY_COOLDOWN_SECONDS = '30'
    LLM_GATEWAY_SCHEDULER_ENABLED = '0'
    PYTHONUTF8 = '1'
}
$previous = @{}
Push-Location -LiteralPath $root
try {
    foreach ($name in $options.Keys) {
        $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $options[$name], 'Process')
    }
    $check = @'
from app.infrastructure.settings import load_settings
from app.infrastructure.gateway_ha import validate_backup
s = load_settings()
assert s.gateway_ha_enabled and s.gateway_backup_model == 'gpt-5.4-mini'
validate_backup(s.llm_base_url, s.gateway_backup_url, s.llm_api_key, s.gateway_backup_key)
'@
    & $python -c $check
    if ($LASTEXITCODE -ne 0) { throw '配置检查失败，未重启。' }
    if ($RestartPreview) {
        foreach ($file in 'settings.py','gateway_ha.py','llm.py') {
            $path = "app\infrastructure\$file"
            if ((Get-FileHash -LiteralPath $path).Hash -ne (Get-FileHash -LiteralPath "tmp\rsi-preview-20261220\$path").Hash) {
                throw '预览副本与项目网关代码不同，已取消重启。'
            }
        }
        $server = Get-GlobexPreviewListener
    }
    Write-Host '本地配置检查通过。未向 OpenAI 发送测试请求，密钥权限和余额未验证。'
    if ($CheckOnly) { return }
    Write-Host '已选择 OpenAI 备用网关。发生切换时将发送本轮模型上下文，可能产生 API 费用。'
    if ($RestartPreview) {
        if ($server) {
            if (Get-NetTCPConnection -State Established -ErrorAction SilentlyContinue | Where-Object {
                $_.LocalPort -eq 8000 -and $_.OwningProcess -eq $server.Id
            }) { throw '当前预览还有连接。请关闭选购和管理页面后再重启。' }
            if ($server.HasExited) { throw '预览进程已改变，已取消重启。' }
            Stop-Process -InputObject $server -ErrorAction Stop
            if (!$server.WaitForExit(10000)) { throw '预览进程未退出。' }
        }
        & $preview
    } else {
        & (Join-Path $PSScriptRoot 'start-local.ps1') -Service backend
    }
    if ($LASTEXITCODE -ne 0) { throw '后端已退出，请检查启动输出。' }
} finally {
    foreach ($name in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
    Pop-Location
}
