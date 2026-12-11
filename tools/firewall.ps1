# Libera o PControl no Firewall do Windows (precisa rodar como administrador).
# Só aceita conexões da rede de casa (rede marcada como Privada) e do Tailscale.
# Em rede Pública (café, hotel, aeroporto) a rede local fica bloqueada: lá, use o Tailscale.
param([int]$Port = 8765, [int]$DiscoveryPort = 8766)

Get-NetFirewallRule -DisplayName "PControl*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule

# Rede de casa: só quando o Windows sabe que é uma rede confiável (perfil Privado/Domínio).
New-NetFirewallRule -DisplayName "PControl (app, rede de casa)" -Direction Inbound -Action Allow -Protocol TCP `
    -LocalPort $Port -RemoteAddress LocalSubnet -Profile Private, Domain | Out-Null
New-NetFirewallRule -DisplayName "PControl (busca na rede)" -Direction Inbound -Action Allow -Protocol UDP `
    -LocalPort $DiscoveryPort -RemoteAddress LocalSubnet -Profile Private, Domain | Out-Null

# Tailscale: a rede dele já é fechada (só aparelhos da sua conta entram), em qualquer perfil.
New-NetFirewallRule -DisplayName "PControl (app, Tailscale)" -Direction Inbound -Action Allow -Protocol TCP `
    -LocalPort $Port -RemoteAddress 100.64.0.0/10 -Profile Any | Out-Null

Write-Host "Firewall liberado para o PControl (porta $Port/TCP; busca $DiscoveryPort/UDP)."

$public = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue |
    Where-Object { $_.NetworkCategory -eq "Public" -and $_.InterfaceAlias -notlike "*Tailscale*" })
foreach ($net in $public) {
    Write-Host ""
    Write-Host ("ATENCAO: a rede '" + $net.Name + "' (" + $net.InterfaceAlias + ") esta marcada como PUBLICA.")
    Write-Host "  Nela o celular so conecta pelo Tailscale. Se for a rede da sua casa, marque como Privada:"
    Write-Host "  Configuracoes > Rede e Internet > (sua rede) > Tipo de perfil de rede: Privada."
}
