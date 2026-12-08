# Cria o arquivo .env a partir do .env.example, pedindo login e senha do portal.
# A senha e lida sem aparecer na tela e nao passa por nenhum outro programa.
$ErrorActionPreference = "Stop"
$raiz = Split-Path -Parent $MyInvocation.MyCommand.Path
$exemplo = Join-Path $raiz ".env.example"
$destino = Join-Path $raiz ".env"

$login = Read-Host "Login do portal"
$senhaSegura = Read-Host "Senha do portal" -AsSecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($senhaSegura)
try { $senha = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }

function Get-SenhaAleatoria { -join ((48..57) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ }) }

$linhas = Get-Content $exemplo | ForEach-Object {
    if ($_ -like "RC_LOGIN=*") { "RC_LOGIN=$login" }
    elseif ($_ -like "RC_SENHA=*") { "RC_SENHA=$senha" }
    elseif ($_ -like "POSTGRES_PASSWORD=*") { "POSTGRES_PASSWORD=$(Get-SenhaAleatoria)" }
    elseif ($_ -like "RC_COLETOR_DB_PASSWORD=*") { "RC_COLETOR_DB_PASSWORD=$(Get-SenhaAleatoria)" }
    elseif ($_ -like "RC_WEB_DB_PASSWORD=*") { "RC_WEB_DB_PASSWORD=$(Get-SenhaAleatoria)" }
    else { $_ }
}
[IO.File]::WriteAllLines($destino, $linhas)
Write-Host ".env criado. Ele esta no .gitignore e nao sera enviado ao GitHub."
