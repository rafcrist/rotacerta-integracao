"""Derivação da situação geral a partir das 4 dimensões (função pura, testável).

1. aplicação local  -> se esta função roda, a web e o banco responderam
2. coletor          -> heartbeat recente?
3. portal           -> situação observada pelo coletor
4. dados            -> atualidade (último incremental) e completude (carga, fila, verificações)
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

HEARTBEAT_MAXIMO = timedelta(seconds=60)
DADOS_VELHOS = timedelta(minutes=3)


@dataclass
class Situacao:
    codigo: str
    titulo: str
    nivel: str            # ok | info | aviso | erro
    detalhes: list[str] = field(default_factory=list)


def _idade(agora: datetime, instante: datetime | None) -> timedelta | None:
    return None if instante is None else agora - instante


def derivar(estado: dict[str, Any], resumo: dict[str, Any], agora: datetime) -> Situacao:
    heartbeat = _idade(agora, estado.get("heartbeat_em"))
    coletor = estado.get("situacao_coletor")
    portal = estado.get("situacao_portal")
    detalhes: list[str] = []

    if heartbeat is None:
        return Situacao("inicializando", "Inicializando", "info",
                        ["O coletor ainda não deu sinal de vida."])
    if heartbeat > HEARTBEAT_MAXIMO or coletor == "parado":
        return Situacao("coletor_indisponivel", "Coletor indisponível", "erro",
                        [f"Último sinal do coletor há {_humano(heartbeat)}. "
                         "Os dados abaixo podem estar desatualizados."])
    if coletor == "acesso_encerrado":
        return Situacao("acesso_encerrado", "Acesso encerrado", "info",
                        ["O portal encerrou o acesso. A base local continua disponível."])
    if coletor == "conta_nao_liberada":
        return Situacao("conta_nao_liberada", "Aguardando liberação da conta", "info",
                        ["O portal ainda está preparando o ambiente."])
    if coletor in ("credenciais_invalidas", "cliente_nao_suportado"):
        return Situacao(coletor, "Intervenção necessária", "erro",
                        ["O portal recusou o acesso (" + coletor.replace("_", " ") + ")."])
    if portal == "manutencao":
        return Situacao("manutencao", "Portal em manutenção", "aviso", _idade_dados(estado, agora))
    if portal == "fora" or estado.get("circuito") == "aberto":
        return Situacao("portal_indisponivel", "Portal indisponível", "aviso",
                        _idade_dados(estado, agora)
                        + ["O coletor tenta de novo em intervalos crescentes (até 5 min)."])
    if estado.get("fase") == "carga_inicial":
        total = estado.get("carga_total_paginas")
        pagina = estado.get("carga_pagina")
        progresso = f"página {min(pagina, total)} de {total}" if total else "iniciando"
        return Situacao("sincronizando", "Sincronizando (carga inicial)", "info",
                        [f"Lista: {progresso}. Históricos pendentes: "
                         f"{resumo.get('historicos_pendentes', 0)}."])
    if portal == "limitando":
        detalhes.append("O portal está limitando requisições; o coletor reduziu o ritmo.")
        return Situacao("limitando", "Portal limitando requisições", "aviso", detalhes)
    if coletor == "recuperando" or portal == "instavel":
        return Situacao("recuperando", "Recuperando de falhas do portal", "aviso",
                        _idade_dados(estado, agora))
    idade_incremental = _idade(agora, estado.get("ultimo_incremental_ok_em"))
    if idade_incremental is None or idade_incremental > DADOS_VELHOS:
        return Situacao("dados_desatualizados", "Dados desatualizados", "aviso",
                        _idade_dados(estado, agora))
    if resumo.get("historicos_pendentes"):
        return Situacao("historicos_pendentes", "Históricos pendentes", "info",
                        [f"{resumo['historicos_pendentes']} histórico(s) na fila."])
    return Situacao("operacional", "Operacional", "ok",
                    [f"Última sincronização há {_humano(idade_incremental)}."])


def _idade_dados(estado: dict[str, Any], agora: datetime) -> list[str]:
    idade = _idade(agora, estado.get("ultimo_incremental_ok_em"))
    if idade is None:
        return ["Nenhuma sincronização incremental concluída ainda."]
    return [f"Dados locais da última sincronização, há {_humano(idade)}."]


def _humano(delta: timedelta | None) -> str:
    if delta is None:
        return "—"
    segundos = int(delta.total_seconds())
    if segundos < 60:
        return f"{max(segundos, 0)} s"
    if segundos < 3600:
        return f"{segundos // 60} min"
    if segundos < 86400:
        return f"{segundos // 3600} h {segundos % 3600 // 60} min"
    return f"{segundos // 86400} d"


humano = _humano
