$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $directorPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $directorPython)) { $directorPython = (Get-Command python -CommandType Application).Source }
    $directorPort = [int](& $directorPython -m core.companion_config)
    if ($LASTEXITCODE -ne 0 -or !$directorPort) { throw 'Cannot read companion port. Run uv sync --python 3.13 first.' }
} finally { Pop-Location }
$directorListeners = Get-NetTCPConnection -LocalPort $directorPort -State Listen -ErrorAction SilentlyContinue
foreach ($directorListener in $directorListeners) {
    $directorProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$($directorListener.OwningProcess)"
    if ($directorProcess.CommandLine -match 'companion_server\.py') {
        Stop-Process -Id $directorListener.OwningProcess
        Write-Output 'Tribunal AI companion stopped; records and worktrees preserved.'
    } else { throw "Port $directorPort belongs to another process; not stopped." }
}
