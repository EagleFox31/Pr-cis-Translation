# Usage : campagne.ps1 <backend_dir> <etiquette> [scenarios...]
param([string]$Backend, [string]$Etiquette, [string[]]$Scenarios)
# Python du backend (venv) : $env:CHARGE_PYTHON, sinon `python`.
$py = if ($env:CHARGE_PYTHON) { $env:CHARGE_PYTHON } else { "python" }
$s = $PSScriptRoot
$env:PYTHONUTF8 = "1"
$c = Get-NetTCPConnection -State Listen -LocalPort 8012 -ErrorAction SilentlyContinue
if ($c) { Stop-Process -Id $c.OwningProcess -Force; Start-Sleep 2 }
Push-Location $Backend
& $py "$s\preparer.py" . 2>&1 | Select-Object -Last 1
& $py "$s\jetons.py" 2>&1 | Select-Object -Last 1
Pop-Location
Start-Process -FilePath $py -ArgumentList "`"$s\lancer.py`"", $Backend -WorkingDirectory $Backend -RedirectStandardError "$s\serveur-$Etiquette.err" -RedirectStandardOutput "$s\serveur-$Etiquette.out" -WindowStyle Hidden
for ($i = 0; $i -lt 90; $i++) { try { Invoke-WebRequest http://127.0.0.1:8012/health -UseBasicParsing -TimeoutSec 2 | Out-Null; break } catch { Start-Sleep 1 } }
Push-Location $s
python jouer.py $Etiquette @Scenarios
Pop-Location
