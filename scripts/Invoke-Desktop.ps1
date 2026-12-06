param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Start', 'Stop', 'Configure', 'Check')]
    [string]$Action,
    [switch]$SkipBuild,
    [switch]$NoPause,
    [string]$Config
)

$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$source = Join-Path $root 'agent\desktop.py'
$frozen = Join-Path $root 'bin\ForgePilotAgent.exe'
$python = Join-Path $root 'agent.venv\Scripts\python.exe'
$client = Join-Path $root 'client\build\Release\ForgePilotClient.exe'
$configArgs = @()
if ($Config) { $configArgs = @('--config', [IO.Path]::GetFullPath($Config)) }
$exitCode = 1

function Invoke-ProjectScript([string]$Name) {
    $script = Join-Path $PSScriptRoot $Name
    if (-not (Test-Path -LiteralPath $script -PathType Leaf)) {
        throw "缺少 scripts\$Name，请检查源码是否完整。"
    }
    & $script
    if ($LASTEXITCODE -ne 0) {
        throw "scripts\$Name 执行失败（退出码 $LASTEXITCODE），请根据上方提示修复后重试。"
    }
}

function Test-SourceRuntime {
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { return $false }
    # The process owner and Qt configuration helper also use this exact venv.
    try {
        & $python -I -c 'import sys, struct, fastapi, httpx, jsonschema, mcp, pydantic, qdrant_client, uvicorn; raise SystemExit(sys.version_info[:2] != (3, 12) or struct.calcsize(''P'') != 8)' *> $null
        return $LASTEXITCODE -eq 0
    } catch { return $false }
}

Push-Location -LiteralPath $root
try {
    if ($Action -ne 'Stop' -and $env:FORGEPILOT_SOURCE_ENV_FAILED -eq '1') {
        throw 'scripts\local-env.cmd 加载失败，请检查本机工具路径配置。'
    }
    # A source checkout always runs current code, even if bin contains an old release.
    if (Test-Path -LiteralPath $source -PathType Leaf) {
        if ($Action -eq 'Start' -and -not (Test-SourceRuntime)) {
            Write-Host '正在准备根目录 agent.venv（需要本机 Python 3.12 和 uv）...'
            Invoke-ProjectScript 'Setup-Agent.cmd'
            if (-not (Test-SourceRuntime)) {
                throw 'agent.venv 不完整，请检查 Python 3.12 x64 和后端依赖。'
            }
        }
        if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
            throw '缺少根目录 agent.venv，请先运行 scripts\Setup-Agent.cmd。'
        }
        $executable = $python
        $launcherArgs = @('-X', 'utf8', '-I', $source)
        if ($Action -eq 'Start') {
            & $executable @launcherArgs status @configArgs
            $status = $LASTEXITCODE
            if ($status -notin @(0, 3)) {
                throw '无法检查当前实例，请检查本机配置目录权限和后端环境。'
            }
            if ($status -eq 3 -and -not $SkipBuild) {
                Write-Host '正在构建并部署当前 Qt 客户端...'
                Invoke-ProjectScript 'Build-Client.cmd'
            } elseif ($status -eq 0) {
                Write-Host '当前实例已运行，正在打开桌面窗口...'
            }
        }
    } elseif (Test-Path -LiteralPath $frozen -PathType Leaf) {
        $executable = $frozen
        $launcherArgs = @()
    } else {
        throw '缺少 agent\desktop.py 或 bin\ForgePilotAgent.exe，请检查源码或重新解压发布包。'
    }

    if ($Action -in @('Start', 'Configure') -and -not (Test-Path -LiteralPath $client -PathType Leaf)) {
        throw '缺少 client\build\Release\ForgePilotClient.exe，请运行 scripts\Build-Client.cmd 或重新解压发布包。'
    }
    $operation = switch ($Action) {
        'Start' { 'desktop' }
        'Stop' { 'stop' }
        'Configure' { 'configure' }
        'Check' { 'check-saved' }
    }
    if ($Action -eq 'Stop') {
        Write-Host '正在关闭当前安装的 ForgePilot 桌面与后端，请稍候...'
    }
    & $executable @launcherArgs $operation @configArgs
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        Write-Host '操作未完成，请查看上方错误及 logs\desktop 下的启动日志。' -ForegroundColor Red
    }
} catch {
    # Only script-authored diagnostics are printed; never dump config or credentials.
    if ($_.Exception -is [System.Management.Automation.RuntimeException]) {
        Write-Host $_.Exception.Message -ForegroundColor Red
    } else {
        Write-Host '启动器操作失败，请检查文件权限、运行环境及 logs\desktop 日志。' -ForegroundColor Red
    }
    $exitCode = 1
} finally {
    Pop-Location
}

if (-not $NoPause -and ($exitCode -ne 0 -or $Action -eq 'Check') -and -not [Console]::IsInputRedirected) {
    [void](Read-Host '按 Enter 关闭窗口')
}
exit $exitCode
