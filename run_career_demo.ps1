# Windows 完整启动脚本：启动工作台（8766）+ 双本机引擎（18747 / 18748），与 README「完整启动」等价。
# 首次使用可带 -Install 自动创建 .venv 并安装全部依赖；日常直接运行 .\run_career_demo.ps1 即可。
# 注意：不要给 python 加 -I，启动器需要把 tools/ 加入模块搜索路径。
param(
    [string]$EngineRoot = $PSScriptRoot,
    [switch]$Install,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'
$enginePath = (Resolve-Path -LiteralPath $EngineRoot).Path
$venvDir = Join-Path $PSScriptRoot '.venv'
$pythonPath = Join-Path $venvDir 'Scripts\python.exe'

if ($Install -or -not (Test-Path -LiteralPath $pythonPath)) {
    if (-not (Test-Path -LiteralPath $pythonPath)) {
        if (-not $Install) {
            Write-Host "未找到 $pythonPath ，请先安装依赖，或直接运行：" -ForegroundColor Yellow
            Write-Host "  .\run_career_demo.ps1 -Install" -ForegroundColor Cyan
            Write-Host "手动安装命令：" -ForegroundColor Yellow
            Write-Host "  python -m venv .venv"
            Write-Host "  .\.venv\Scripts\python.exe -m pip install -r requirements-offerpilot.txt -r interview_agent\requirements.lock.txt"
            exit 1
        }
        Write-Host "[OfferPilot] 正在创建虚拟环境 .venv ..." -ForegroundColor Cyan
        & python -m venv $venvDir
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    Write-Host "[OfferPilot] 正在安装工作台与引擎依赖 ..." -ForegroundColor Cyan
    & $pythonPath -m pip install --upgrade pip
    & $pythonPath -m pip install -r (Join-Path $PSScriptRoot 'requirements-offerpilot.txt') -r (Join-Path $PSScriptRoot 'interview_agent\requirements.lock.txt')
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

# 检查 Node.js 版本（浏览器自动化代理需要 Node.js >= 22；缺少时仅警告，不阻断纯对话/知识库模式）
$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if (-not $nodeCmd) {
    Write-Warning "未检测到 Node.js。工作台与 AI 对话可正常使用，但采集/发招呼语需要安装 Node.js >= 22。"
} else {
    $nodeVer = (& $nodeCmd.Source -v 2>$null) -replace '^v', ''
    $nodeMajor = 0
    if ($nodeVer -match '^(\d+)') { $nodeMajor = [int]$Matches[1] }
    if ($nodeMajor -lt 22) {
        Write-Warning "当前 Node.js 版本为 v$nodeVer，采集/发招呼语需要 Node.js >= 22，建议升级后再连接 Chrome。"
    }
}

$env:NO_PROXY = '127.0.0.1,localhost'
& $pythonPath -X utf8 -B (Join-Path $PSScriptRoot 'tools\run_career_demo.py') --engine-root $enginePath @ExtraArgs
exit $LASTEXITCODE
