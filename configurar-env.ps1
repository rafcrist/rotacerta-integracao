# Cria (ou atualiza) o arquivo .env a partir do .env.example, pedindo login e senha do portal.
# A senha e lida sem aparecer na tela e nao passa por nenhum outro programa.
# Se o .env ja existir, as senhas do banco sao MANTIDAS: o volume do Postgres foi criado com elas,
# e trocar as senhas faria o coletor e a web perderem o acesso ao banco.
$ErrorActionPreference = "Stop"
$raiz = Split-Path -Parent $MyInvocation.MyCommand.Path
$exemplo = Join-Path $raiz ".env.example"
$destino = Join-Path $raiz ".env"

$existentes = @{}
if (Test-Path $destino) {
    foreach ($linha in Get-Content $destino) {
        if ($linha -match '^(POSTGRES_PASSWORD|RC_COLETOR_DB_PASSWORD|RC_WEB_DB_PASSWORD)=(.+)$') {
            $existentes[$Matches[1]] = $Matches[2]
        }
    }
    Write-Host ".env ja existe: login e senha do portal serao substituidos; senhas do banco mantidas."
}

$login = Read-Host "Login do portal"
$senhaSegura = Read-Host "Senha do portal" -AsSecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($senhaSegura)
try { $senha = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }

if ([string]::IsNullOrWhiteSpace($login) -or [string]::IsNullOrEmpty($senha)) {
    Write-Host "Login e senha sao obrigatorios. Nada foi alterado."
    exit 1
}

function Get-SenhaAleatoria {
    $bytes = New-Object byte[] 18
    $gerador = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $gerador.GetBytes($bytes) } finally { $gerador.Dispose() }
    -join ($bytes | ForEach-Object { $_.ToString("x2") })
}

function Get-SenhaBanco([string]$nome) {
    if ($existentes.ContainsKey($nome)) { return $existentes[$nome] }
    return Get-SenhaAleatoria
}

$linhas = Get-Content $exemplo | ForEach-Object {
    if ($_ -like "RC_LOGIN=*") { "RC_LOGIN=$login" }
    elseif ($_ -like "RC_SENHA=*") { "RC_SENHA=$senha" }
    elseif ($_ -like "POSTGRES_PASSWORD=*") { "POSTGRES_PASSWORD=$(Get-SenhaBanco 'POSTGRES_PASSWORD')" }
    elseif ($_ -like "RC_COLETOR_DB_PASSWORD=*") { "RC_COLETOR_DB_PASSWORD=$(Get-SenhaBanco 'RC_COLETOR_DB_PASSWORD')" }
    elseif ($_ -like "RC_WEB_DB_PASSWORD=*") { "RC_WEB_DB_PASSWORD=$(Get-SenhaBanco 'RC_WEB_DB_PASSWORD')" }
    else { $_ }
}
[IO.File]::WriteAllLines($destino, $linhas)
Write-Host ".env gravado. Ele esta no .gitignore e nao sera enviado ao GitHub."
