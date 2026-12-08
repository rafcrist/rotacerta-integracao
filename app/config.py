"""Configuração centralizada, lida das variáveis de ambiente (nunca do código)."""

import os
from dataclasses import dataclass


def _int(nome: str, padrao: int) -> int:
    valor = os.environ.get(nome, "").strip()
    return int(valor) if valor else padrao


@dataclass(frozen=True)
class Config:
    database_url: str
    base_url: str
    login: str
    senha: str
    cliente_id: str = "rotacerta-coletor/1.0"
    intervalo_incremental_s: int = 30
    sobreposicao_s: int = 120
    intervalo_verificacao_s: int = 300
    intervalo_reconciliacao_s: int = 1800
    intervalo_min_reconciliacao_s: int = 600
    intervalo_conta_s: int = 300
    lote_detalhes_carga: int = 10
    lote_detalhes_incremental: int = 20
    timeout_conexao_s: float = 5.0
    timeout_leitura_s: float = 15.0

    def __repr__(self) -> str:  # nunca imprimir a senha por acidente
        return f"Config(base_url={self.base_url!r}, login={self.login!r}, senha='***')"


def carregar() -> Config:
    return Config(
        database_url=os.environ["DATABASE_URL"],
        base_url=os.environ.get("RC_BASE_URL", "https://rotacerta.solucoesterceirizadas.com.br"),
        login=os.environ["RC_LOGIN"],
        senha=os.environ["RC_SENHA"],
        cliente_id=os.environ.get("RC_CLIENTE_ID", "rotacerta-coletor/1.0"),
        intervalo_incremental_s=_int("RC_INTERVALO_INCREMENTAL_S", 30),
        sobreposicao_s=_int("RC_SOBREPOSICAO_S", 120),
        intervalo_verificacao_s=_int("RC_INTERVALO_VERIFICACAO_S", 300),
        intervalo_reconciliacao_s=_int("RC_INTERVALO_RECONCILIACAO_S", 1800),
    )
