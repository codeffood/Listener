$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONDONTWRITEBYTECODE = '1'
Write-Host 'Listener: http://127.0.0.1:19082'
Write-Host ('Independent data: ' + (Join-Path $PSScriptRoot 'data'))
python -m uvicorn main:app --host 127.0.0.1 --port 19082
if ($LASTEXITCODE -ne 0) { throw 'Listener local server stopped with an error' }