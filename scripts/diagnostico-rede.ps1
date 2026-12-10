# Diagnóstico de acesso ao SIGASE (sigase.vercel.app).
# Só LÊ informações do computador: não altera nada. Rode no computador que não consegue acessar:
#   botão direito no Iniciar > Terminal (ou PowerShell) > cole o conteúdo deste arquivo e tecle Enter.
# Ao final, copie todo o resultado e mande para quem está ajudando.

$site = 'sigase.vercel.app'
function Linha($t) { Write-Host "`n== $t" -ForegroundColor Cyan }

Linha 'Computador'
"Windows: $((Get-CimInstance Win32_OperatingSystem).Caption) $((Get-CimInstance Win32_OperatingSystem).Version)"
"Data/hora do computador: $(Get-Date -Format 'dd/MM/yyyy HH:mm:ss')  (o certificado do site vale de 31/10/2026 a 29/01/2027)"
try {
  $h = (Invoke-WebRequest -UseBasicParsing -Method Head -Uri 'http://www.google.com' -TimeoutSec 10).Headers['Date']
  "Hora da internet: $h"
} catch { "Hora da internet: não foi possível consultar" }

Linha 'DNS configurado'
Get-DnsClientServerAddress -AddressFamily IPv4 | Where-Object { $_.ServerAddresses } | ForEach-Object { "$($_.InterfaceAlias): $($_.ServerAddresses -join ', ')" }

Linha "Resolução de $site"
foreach ($srv in @('', '8.8.8.8', '1.1.1.1')) {
  $nome = if ($srv) { $srv } else { 'DNS da rede' }
  try {
    $p = @{ Name = $site; Type = 'A'; DnsOnly = $true; ErrorAction = 'Stop' }
    if ($srv) { $p.Server = $srv }
    $ips = (Resolve-DnsName @p | Where-Object { $_.Type -eq 'A' }).IPAddress -join ', '
    "{0,-12} -> {1}" -f $nome, $ips
  } catch { "{0,-12} -> FALHOU: {1}" -f $nome, $_.Exception.Message }
}

Linha 'Arquivo hosts (linhas com vercel ou sigase)'
$hosts = Get-Content "$env:WINDIR\System32\drivers\etc\hosts" -ErrorAction SilentlyContinue | Where-Object { $_ -match 'vercel|sigase' -and $_ -notmatch '^\s*#' }
if ($hosts) { $hosts } else { 'nenhuma (ok)' }

Linha 'Proxy'
(netsh winhttp show proxy) -join ' ' -replace '\s+', ' '
$ie = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue
"Proxy do navegador ligado: $([bool]$ie.ProxyEnable)  Servidor: $($ie.ProxyServer)  Script: $($ie.AutoConfigURL)"

Linha 'Conexão na porta 443 (HTTPS)'
$t = Test-NetConnection $site -Port 443 -WarningAction SilentlyContinue
"Endereço: $($t.RemoteAddress)  Conectou: $($t.TcpTestSucceeded)"

Linha 'Certificado raiz da Google (GTS Root R1), usado pelo site'
$raiz = Get-ChildItem Cert:\LocalMachine\Root, Cert:\CurrentUser\Root -ErrorAction SilentlyContinue | Where-Object { $_.Subject -like '*GTS Root R1*' }
if ($raiz) { "Presente (válido até $($raiz[0].NotAfter.ToString('dd/MM/yyyy')))" } else { 'AUSENTE: o Windows ainda não baixou esse certificado raiz (o teste abaixo pode instalar sozinho se a internet permitir)' }

Linha 'Acesso ao site'
try {
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
  $r = Invoke-WebRequest -UseBasicParsing -Uri "https://$site/healthz" -TimeoutSec 20
  "OK: HTTP $($r.StatusCode) $($r.Content)"
} catch {
  "FALHOU: $($_.Exception.Message)"
  if ($_.Exception.InnerException) { "Detalhe: $($_.Exception.InnerException.Message)" }
}
Write-Host "`nFim do diagnóstico. Copie todo o texto acima." -ForegroundColor Green
