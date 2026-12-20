# Credenciais do MT5 vêm do ambiente (nunca do repositório):
#   $env:MT5_LOGIN, $env:MT5_PASSWORD e $env:MT5_SERVER
if (-not $env:MT5_LOGIN -or -not $env:MT5_PASSWORD) {
    Write-Host "Defina MT5_LOGIN e MT5_PASSWORD no ambiente antes de rodar este script." -ForegroundColor Red
    Read-Host "Enter"
    exit 1
}
$mt5Server = if ($env:MT5_SERVER) { $env:MT5_SERVER } else { "MetaQuotes-Demo" }

# Substitui apenas mcpServers no backup original (sem reprocessar JSON inteiro)
$configPath = "$env:LOCALAPPDATA\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Roaming\Claude\claude_desktop_config.json"
$backup     = "$env:LOCALAPPDATA\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Roaming\Claude\claude_desktop_config.backup.json"

# Le o backup original (JSON valido)
$content = [System.IO.File]::ReadAllText($backup, [System.Text.Encoding]::UTF8)

# ConvertTo-Json escapa aspas, barras e tabs da senha (interpolar direto quebraria o JSON)
$argsJson = ConvertTo-Json -Compress -InputObject @("--login", "$($env:MT5_LOGIN)", "--password", "$($env:MT5_PASSWORD)", "--server", $mt5Server, "--transport", "stdio")

$mcpBlock = @"
"mcpServers": {
    "metatrader": {
      "command": "C:\\Users\\TGL Solutions\\AppData\\Roaming\\Python\\Python313\\Scripts\\metatrader-mcp-server.exe",
      "args": $argsJson
    }
  }
"@

# Substitui "mcpServers": {} pelo bloco correto
# .Replace('$','$$'): um "$" na senha não pode virar referência de grupo do -replace
$newContent = $content -replace '"mcpServers":\s*\{\}', $mcpBlock.Replace('$', '$$')

# Valida
try {
    $newContent | ConvertFrom-Json | Out-Null
    Write-Host "JSON valido!" -ForegroundColor Green
} catch {
    Write-Host "ERRO: $_ " -ForegroundColor Red
    Write-Host "Restaurando backup sem alteracao..." -ForegroundColor Yellow
    [System.IO.File]::WriteAllText($configPath, $content, (New-Object System.Text.UTF8Encoding $false))
    Read-Host "Enter"
    exit 1
}

# Salva sem BOM
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText($configPath, $newContent, $utf8NoBom)

Write-Host "Salvo! Reabra o Cowork agora." -ForegroundColor Green
Read-Host "Enter"
