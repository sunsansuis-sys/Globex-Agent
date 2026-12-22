#requires -Version 5.1
<#
一键启动脚本：按依赖顺序启动本机三个服务，每个服务各占一个独立 PowerShell 窗口。

启动顺序（与 startup.txt 一致）：
  1. 向量模型 embedding  http://127.0.0.1:8001  （模型加载完成后 /health 才返回 200）
  2. 后端 backend        http://127.0.0.1:8000
  3. 前端 frontend       http://127.0.0.1:5173

已经在运行的服务会自动跳过，不会重复启动；停止服务请关闭对应窗口或按 Ctrl+C。

用法（与直接运行 scripts\start-local.ps1 相同，无需额外参数）：
  .\start-all.ps1
  .\start-all.ps1 -EmbeddingDevice cpu
  .\start-all.ps1 -NoBrowser
#>
param(
    # 向量模型运行设备；无 CUDA 时传 cpu。
    [ValidateSet('cpu', 'cuda')]
    [string]$EmbeddingDevice = 'cuda',
    # 指定后启动完成不自动打开浏览器。
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$launcher = Join-Path $root 'scripts\start-local.ps1'
if (!(Test-Path $launcher)) { throw "找不到启动入口：$launcher" }

function Test-LocalHealth([string]$Url) {
    # 后端须明确报告 ready，拒绝重定向、仅存活及错误页面。
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 3 -MaximumRedirection 0 -ErrorAction Stop
        if ($response.StatusCode -ne 200) { return $false }
        if ($Url.EndsWith('/readyz')) {
            $body = $response.Content | ConvertFrom-Json -ErrorAction Stop
            return $body.status -ceq 'ready'
        }
        return $true
    } catch {
        return $false
    }
}

function Start-ServiceWindow {
    param([string]$Name, [string]$Service, [string[]]$ExtraArgs = @())
    # 新窗口运行 scripts\start-local.ps1；-NoExit 保证报错信息留在窗口里。
    $argList = @('-NoExit', '-File', $launcher, $Service) + $ExtraArgs
    Start-Process powershell.exe -ArgumentList $argList | Out-Null
    Write-Host "已在新窗口启动 $Name。" -ForegroundColor Cyan
}

function Wait-Service {
    param([string]$Name, [string]$Url, [int]$TimeoutSec)
    Write-Host "等待 $Name 就绪（$Url，最长 $TimeoutSec 秒）..." -ForegroundColor DarkGray
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        if (Test-LocalHealth $Url) {
            Write-Host "$Name 已就绪。" -ForegroundColor Green
            return $true
        }
        Start-Sleep -Seconds 2
    }
    Write-Host "$Name 在 $TimeoutSec 秒内未就绪，请到对应窗口查看日志。" -ForegroundColor Red
    return $false
}

function Start-Step {
    param([string]$Name, [string]$Service, [string]$Url, [int]$TimeoutSec, [string[]]$ExtraArgs = @())
    if (Test-LocalHealth $Url) {
        Write-Host "$Name 已在运行（$Url），跳过。" -ForegroundColor Yellow
        return
    }
    # 已存活但依赖未就绪时等待原进程，避免在同一端口重复启动。
    if ($Service -ne 'backend' -or !(Test-LocalHealth 'http://127.0.0.1:8000/livez')) {
        Start-ServiceWindow -Name $Name -Service $Service -ExtraArgs $ExtraArgs
    }
    if (!(Wait-Service -Name $Name -Url $Url -TimeoutSec $TimeoutSec)) {
        throw "$Name 启动失败，后续步骤已中止。"
    }
}

Write-Host '== Globex 一键启动 ==' -ForegroundColor White
Write-Host "embedding 设备：$EmbeddingDevice"

# 1) 向量模型：后端检索依赖它，必须最先就绪。
Start-Step -Name '向量模型 embedding' -Service 'embedding' -Url 'http://127.0.0.1:8001/health' `
    -TimeoutSec 300 -ExtraArgs @('-EmbeddingDevice', $EmbeddingDevice)

# 2) 后端：start-local.ps1 会先做配置检查，再拉起 uvicorn。
Start-Step -Name '后端 backend' -Service 'backend' -Url 'http://127.0.0.1:8000/readyz' -TimeoutSec 180

# 3) 前端：Vite dev server，探测首页即可。
Start-Step -Name '前端 frontend' -Service 'frontend' -Url 'http://127.0.0.1:5173/' -TimeoutSec 120

Write-Host '== 全部服务就绪 ==' -ForegroundColor White
if (-not $NoBrowser) {
    Start-Process 'http://127.0.0.1:5173'
}
