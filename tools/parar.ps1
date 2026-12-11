# Para o PControl: primeiro o supervisor (senão ele reinicia o servidor), depois o servidor.
$root = Split-Path -Parent $PSScriptRoot
$server = Join-Path $root "server.py"

$all = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'")
# Só o PControl do usuário: servidores de teste rodam por tests\_srv_entry.py e nunca entram aqui.
$mine = @($all | Where-Object { $_.CommandLine -like "*$server*" -and $_.CommandLine -notlike "*\tests\*" })
# O supervisor pode ter sido aberto com caminho relativo: ele é achado por ser o pai de um servidor.
$parentIds = @($mine | ForEach-Object { $_.ParentProcessId })
$parents = @($all | Where-Object { $parentIds -contains $_.ProcessId -and $_.CommandLine -like "*server.py*" })

$supervisors = @($mine + $parents | Where-Object { $_.CommandLine -notlike "*--filho*" } | Sort-Object ProcessId -Unique)
$servers = @($mine | Where-Object { $_.CommandLine -like "*--filho*" })

foreach ($p in $supervisors + $servers) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host ("PControl parado (PID " + $p.ProcessId + ").")
}
