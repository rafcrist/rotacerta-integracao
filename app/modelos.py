"""Contratos de dados do portal (validação com Pydantic).

Regras:
- Campos exigidos pelo manual precisam EXISTIR na resposta (podem ser null quando isso é legítimo).
- Campos desconhecidos são aceitos e preservados (extra="allow"): o portal pode evoluir.
- status é texto livre: um status novo não quebra nada.
- Dinheiro e peso em Decimal; instantes precisam ter fuso horário.
- No detalhe, "ocorrencias" é obrigatório: lista vazia é legítima, chave ausente é resposta inválida.
"""

import hashlib
import json
from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "EntregaDetalhe",
    "EntregaResumo",
    "Ocorrencia",
    "PaginaEntregas",
    "ValidationError",
    "hash_historico",
    "hash_versao",
    "json_estavel",
]


class _Base(BaseModel):
    model_config = ConfigDict(extra="allow")


class Local(_Base):
    cidade: str | None
    uf: str | None


class Destinatario(Local):
    nome: str | None


class Ocorrencia(_Base):
    tipo: str | None
    descricao: str | None
    local: str | None
    ocorrido_em: AwareDatetime


class EntregaResumo(_Base):
    codigo_rastreio: str = Field(min_length=1)
    nota_fiscal: str | None
    pedido_cliente: str | None
    destinatario: Destinatario
    origem: Local
    peso_kg: Decimal | None = Field(ge=0)
    volumes: int | None = Field(ge=0)
    valor_mercadoria: Decimal | None = Field(ge=0)
    valor_frete: Decimal | None = Field(ge=0)
    status: str = Field(min_length=1)
    previsao_entrega: date | None
    entregue_em: AwareDatetime | None
    criado_em: AwareDatetime
    atualizado_em: AwareDatetime
    ultima_ocorrencia: Ocorrencia | None = None


class EntregaDetalhe(EntregaResumo):
    ocorrencias: list[Ocorrencia]  # obrigatório (sem valor padrão)


class PaginaEntregas(_Base):
    # Os itens são validados um a um depois (um item ruim não derruba a página inteira).
    itens: list[dict[str, Any]]
    pagina: int = Field(ge=1)
    por_pagina: int = Field(ge=1)
    total: int = Field(ge=0)
    total_paginas: int = Field(ge=0)


# Campos do manual que participam do hash de versão. São os campos comuns à lista e ao detalhe
# (por contrato). Campos extras ficam fora do hash para que uma diferença entre a representação
# resumida e a detalhada nunca gere conflitos falsos; eles continuam preservados em dados_brutos.
CAMPOS_VERSIONADOS = (
    "codigo_rastreio", "nota_fiscal", "pedido_cliente", "destinatario", "origem", "peso_kg",
    "volumes", "valor_mercadoria", "valor_frete", "status", "previsao_entrega", "entregue_em",
    "criado_em", "atualizado_em",
)


def json_estavel(valor: Any) -> str:
    """JSON determinístico (chaves ordenadas), usado para hashes e para gravar JSONB."""
    return json.dumps(valor, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _sha256(texto: str) -> str:
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


# Dentro dos objetos aninhados, só as chaves do manual (extras ficam nos dados brutos).
_INCLUIR_NO_HASH: dict[str, Any] = {
    **{campo: True for campo in CAMPOS_VERSIONADOS},
    "destinatario": {"nome", "cidade", "uf"},
    "origem": {"cidade", "uf"},
}


def hash_versao(entrega: EntregaResumo) -> str:
    dados = entrega.model_dump(mode="json", include=_INCLUIR_NO_HASH)
    # Instantes normalizados para UTC: "-03:00" e "Z" do mesmo instante dão o mesmo hash.
    for campo in ("criado_em", "atualizado_em", "entregue_em"):
        valor = getattr(entrega, campo)
        dados[campo] = valor.timestamp() if valor else None
    return _sha256(json_estavel(dados))


def hash_historico(ocorrencias: list[Ocorrencia]) -> str:
    itens = [o.model_dump(mode="json") for o in ocorrencias]
    for item, o in zip(itens, ocorrencias, strict=True):
        item["ocorrido_em"] = o.ocorrido_em.timestamp()
    return _sha256(json_estavel(itens))
