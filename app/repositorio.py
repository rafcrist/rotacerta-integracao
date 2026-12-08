"""Todo o SQL do coletor. Funções pequenas, SQL explícito e sempre parametrizado (%s).

Regra de ouro: estas funções NÃO abrem transação sozinhas (exceto onde dito). Quem chama decide
o que precisa ser atômico, com `with conn.transaction():`, e nunca segura uma transação
aberta durante uma requisição HTTP.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.modelos import EntregaDetalhe, EntregaResumo, hash_historico, hash_versao, json_estavel

MAX_EVENTOS = 500
PRIORIDADE_RECENTE = 0
PRIORIDADE_NORMAL = 1


def _jsonb(valor: Any) -> Jsonb:
    return Jsonb(valor, dumps=json_estavel)


class Resultado(Enum):
    INSERIDA = "inserida"
    ATUALIZADA = "atualizada"
    IGUAL = "igual"
    CONFLITO = "conflito_mesma_versao"   # mesmo atualizado_em, conteúdo diferente
    ANTIGA = "resposta_antiga"           # atualizado_em menor que o gravado: descartada


@dataclass
class Gravado:
    atualizado_em: datetime
    versao_hash: str
    ultima_ocorrencia: Any
    historico_versao: datetime | None
    dados_brutos: dict


def _gravado(conn: psycopg.Connection, codigo: str) -> Gravado | None:
    # FOR UPDATE: trava a linha até o fim da transação de quem chamou.
    linha = conn.execute(
        """SELECT atualizado_em_portal, versao_hash, ultima_ocorrencia, historico_versao, dados_brutos
             FROM entregas WHERE codigo_rastreio = %s FOR UPDATE""", (codigo,)).fetchone()
    return Gravado(*linha) if linha else None


def _colunas(e: EntregaResumo, bruto: dict) -> dict[str, Any]:
    return {
        "codigo": e.codigo_rastreio, "nota_fiscal": e.nota_fiscal, "pedido": e.pedido_cliente,
        "dest_nome": e.destinatario.nome, "dest_cidade": e.destinatario.cidade,
        "dest_uf": e.destinatario.uf, "orig_cidade": e.origem.cidade, "orig_uf": e.origem.uf,
        "peso": e.peso_kg, "volumes": e.volumes, "valor_merc": e.valor_mercadoria,
        "valor_frete": e.valor_frete, "status": e.status, "previsao": e.previsao_entrega,
        "entregue_em": e.entregue_em, "criado": e.criado_em, "atualizado": e.atualizado_em,
        "hash": hash_versao(e), "bruto": _jsonb(bruto),
        "ultima_oc": _jsonb(e.ultima_ocorrencia.model_dump(mode="json"))
        if e.ultima_ocorrencia else None,
    }


def comparar_versao(gravado: Gravado | None, recebido_em: datetime, recebido_hash: str) -> Resultado:
    """Regra de versão (pura, fácil de testar). A versão é o par (atualizado_em, hash)."""
    if gravado is None:
        return Resultado.INSERIDA
    if recebido_em > gravado.atualizado_em:
        return Resultado.ATUALIZADA
    if recebido_em < gravado.atualizado_em:
        return Resultado.ANTIGA
    if recebido_hash == gravado.versao_hash:
        return Resultado.IGUAL
    # Mesmo horário, conteúdo diferente. A API não oferece outro critério de desempate:
    # aceitamos a leitura mais recente e pedimos o detalhe para confirmar (ver ARQUITETURA §5).
    return Resultado.CONFLITO


def gravar_entrega(conn: psycopg.Connection, e: EntregaResumo, bruto: dict, agora: datetime,
                   origem: str, prioridade: int = PRIORIDADE_NORMAL) -> Resultado:
    """Upsert versionado de uma entrega (vinda da lista ou do detalhe).

    - Nunca regride: resposta antiga é descartada.
    - A lista nunca toca no histórico; se perceber que ele pode estar velho, põe na fila.
    - Campos que só existem no detalhe são preservados (merge dos dados brutos).
    Deve ser chamada DENTRO de uma transação.
    """
    bruto = {k: v for k, v in bruto.items() if k != "ocorrencias"}
    gravado = _gravado(conn, e.codigo_rastreio)
    resultado = comparar_versao(gravado, e.atualizado_em, hash_versao(e))
    col = _colunas(e, bruto)

    if resultado is Resultado.INSERIDA:
        conn.execute(
            """INSERT INTO entregas (codigo_rastreio, nota_fiscal, pedido_cliente, destinatario_nome,
                   destinatario_cidade, destinatario_uf, origem_cidade, origem_uf, peso_kg, volumes,
                   valor_mercadoria, valor_frete, status, previsao_entrega, entregue_em,
                   criado_em_portal, atualizado_em_portal, versao_hash, dados_brutos,
                   ultima_ocorrencia, primeira_vez_vista_em, ultima_vez_vista_em)
               VALUES (%(codigo)s, %(nota_fiscal)s, %(pedido)s, %(dest_nome)s, %(dest_cidade)s,
                   %(dest_uf)s, %(orig_cidade)s, %(orig_uf)s, %(peso)s, %(volumes)s, %(valor_merc)s,
                   %(valor_frete)s, %(status)s, %(previsao)s, %(entregue_em)s, %(criado)s,
                   %(atualizado)s, %(hash)s, %(bruto)s, %(ultima_oc)s, %(agora)s, %(agora)s)""",
            {**col, "agora": agora})
    elif resultado in (Resultado.ATUALIZADA, Resultado.CONFLITO):
        mesclado = {**(gravado.dados_brutos or {}), **bruto}
        conn.execute(
            """UPDATE entregas SET nota_fiscal=%(nota_fiscal)s, pedido_cliente=%(pedido)s,
                   destinatario_nome=%(dest_nome)s, destinatario_cidade=%(dest_cidade)s,
                   destinatario_uf=%(dest_uf)s, origem_cidade=%(orig_cidade)s, origem_uf=%(orig_uf)s,
                   peso_kg=%(peso)s, volumes=%(volumes)s, valor_mercadoria=%(valor_merc)s,
                   valor_frete=%(valor_frete)s, status=%(status)s, previsao_entrega=%(previsao)s,
                   entregue_em=%(entregue_em)s, criado_em_portal=%(criado)s,
                   atualizado_em_portal=%(atualizado)s, versao_hash=%(hash)s, dados_brutos=%(bruto)s,
                   ultima_ocorrencia=COALESCE(%(ultima_oc)s, ultima_ocorrencia),
                   ultima_vez_vista_em=%(agora)s, suspeita_ausencia_em=NULL, ausente_desde=NULL
                 WHERE codigo_rastreio=%(codigo)s""",
            {**col, "bruto": _jsonb(mesclado), "agora": agora})
    else:  # IGUAL ou ANTIGA: só registra que a entrega existe no portal
        conn.execute(
            """UPDATE entregas SET ultima_vez_vista_em=%s, suspeita_ausencia_em=NULL,
                   ausente_desde=NULL WHERE codigo_rastreio=%s""", (agora, e.codigo_rastreio))

    if origem == "lista" and resultado is not Resultado.ANTIGA:
        historico_velho = (
            gravado is None
            or gravado.historico_versao is None
            or gravado.historico_versao < e.atualizado_em
            or (e.ultima_ocorrencia is not None and gravado.ultima_ocorrencia is not None
                and gravado.ultima_ocorrencia != e.ultima_ocorrencia.model_dump(mode="json"))
        )
        if resultado is Resultado.CONFLITO:
            # O portal mudou o conteúdo sem mudar o horário: o detalhe decide, com prioridade.
            enfileirar(conn, e.codigo_rastreio, e.atualizado_em, agora, PRIORIDADE_RECENTE)
        elif historico_velho:
            enfileirar(conn, e.codigo_rastreio, e.atualizado_em, agora, prioridade)
    return resultado


# ---------------- fila persistente ----------------
def enfileirar(conn: psycopg.Connection, codigo: str, versao: datetime, agora: datetime,
               prioridade: int = PRIORIDADE_NORMAL) -> None:
    """Põe (ou mantém) a entrega na fila. Uma versão mais nova "zera" as tentativas."""
    conn.execute(
        """INSERT INTO fila_historico AS f (codigo_rastreio, versao_esperada, prioridade,
               pendente_desde, proxima_tentativa_em)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (codigo_rastreio) DO UPDATE SET
               prioridade = LEAST(f.prioridade, EXCLUDED.prioridade),
               versao_esperada = GREATEST(f.versao_esperada, EXCLUDED.versao_esperada),
               tentativas = CASE WHEN EXCLUDED.versao_esperada > f.versao_esperada
                                 THEN 0 ELSE f.tentativas END,
               proxima_tentativa_em = CASE WHEN EXCLUDED.versao_esperada > f.versao_esperada
                                 THEN EXCLUDED.proxima_tentativa_em ELSE f.proxima_tentativa_em END""",
        (codigo, versao, prioridade, agora, agora))


@dataclass
class Tarefa:
    codigo: str
    versao_esperada: datetime
    tentativas: int


def proximas_tarefas(conn: psycopg.Connection, limite: int, agora: datetime) -> list[Tarefa]:
    """Metade do lote para mudanças recentes; o resto por ordem de chegada (evita starvation)."""
    recentes = conn.execute(
        """SELECT codigo_rastreio, versao_esperada, tentativas FROM fila_historico
            WHERE proxima_tentativa_em <= %s AND prioridade = 0
            ORDER BY pendente_desde, codigo_rastreio LIMIT %s""",
        (agora, max(1, limite // 2))).fetchall()
    escolhidos = [r[0] for r in recentes]
    antigas = conn.execute(
        """SELECT codigo_rastreio, versao_esperada, tentativas FROM fila_historico
            WHERE proxima_tentativa_em <= %s AND NOT (codigo_rastreio = ANY(%s))
            ORDER BY pendente_desde, codigo_rastreio LIMIT %s""",
        (agora, escolhidos, limite - len(recentes))).fetchall()
    return [Tarefa(*r) for r in recentes + antigas]


def adiar_tarefa(conn: psycopg.Connection, codigo: str, erro: str, agora: datetime) -> None:
    """Falha específica desta entrega: tenta de novo mais tarde, sem travar as outras."""
    conn.execute(
        """UPDATE fila_historico SET tentativas = tentativas + 1, ultimo_erro = %s,
               proxima_tentativa_em = %s + make_interval(secs => LEAST(3600, 30 * power(2, tentativas)))
            WHERE codigo_rastreio = %s""", (erro[:500], agora, codigo))


def gravar_detalhe(conn: psycopg.Connection, d: EntregaDetalhe, bruto: dict,
                   agora: datetime) -> tuple[Resultado, bool]:
    """Aplica um detalhe: entrega + histórico + fila, tudo numa transação só.

    Devolve (resultado, histórico_mudou). Se o detalhe for mais antigo do que o esperado,
    NADA é alterado no histórico e a tarefa continua na fila (com backoff).
    """
    with conn.transaction():
        resultado = gravar_entrega(conn, d, bruto, agora, origem="detalhe")
        esperado = conn.execute(
            "SELECT versao_esperada FROM fila_historico WHERE codigo_rastreio=%s FOR UPDATE",
            (d.codigo_rastreio,)).fetchone()
        atual = conn.execute(
            "SELECT historico_versao, historico_hash FROM entregas WHERE codigo_rastreio=%s",
            (d.codigo_rastreio,)).fetchone()
        historico_versao, historico_hash_antigo = atual
        desatualizado = (
            resultado is Resultado.ANTIGA
            or (esperado is not None and d.atualizado_em < esperado[0])
            or (historico_versao is not None and d.atualizado_em < historico_versao)
        )
        if desatualizado:
            if esperado is None:  # veio da auditoria: garante que a versão nova será buscada
                versao = conn.execute(
                    "SELECT atualizado_em_portal FROM entregas WHERE codigo_rastreio=%s",
                    (d.codigo_rastreio,)).fetchone()[0]
                enfileirar(conn, d.codigo_rastreio, versao, agora)
            adiar_tarefa(conn, d.codigo_rastreio, "detalhe_desatualizado", agora)
            return Resultado.ANTIGA, False

        novo_hash = hash_historico(d.ocorrencias)
        if novo_hash != historico_hash_antigo:
            conn.execute("DELETE FROM ocorrencias WHERE codigo_rastreio=%s", (d.codigo_rastreio,))
            brutos = bruto.get("ocorrencias", [])
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO ocorrencias (codigo_rastreio, seq, tipo, descricao, local,
                           ocorrido_em, dados_brutos) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    [(d.codigo_rastreio, i, o.tipo, o.descricao, o.local, o.ocorrido_em,
                      _jsonb(brutos[i] if i < len(brutos) else o.model_dump(mode="json")))
                     for i, o in enumerate(d.ocorrencias)])
        conn.execute(
            """UPDATE entregas SET historico_versao=%s, historico_hash=%s, historico_verificado_em=%s
                WHERE codigo_rastreio=%s""", (d.atualizado_em, novo_hash, agora, d.codigo_rastreio))
        conn.execute(
            "DELETE FROM fila_historico WHERE codigo_rastreio=%s AND versao_esperada <= %s",
            (d.codigo_rastreio, d.atualizado_em))
        return resultado, novo_hash != historico_hash_antigo


# ---------------- presença / ausência ----------------
def marcar_suspeitas(conn: psycopg.Connection, vistos: set[str], agora: datetime) -> list[str]:
    """Após uma reconciliação COMPLETA: quem não apareceu vira suspeito e vai para a fila."""
    suspeitos = [r[0] for r in conn.execute(
        """SELECT codigo_rastreio FROM entregas
            WHERE ausente_desde IS NULL AND NOT (codigo_rastreio = ANY(%s))""",
        (list(vistos),)).fetchall()]
    for codigo in suspeitos:
        conn.execute(
            """UPDATE entregas SET suspeita_ausencia_em = COALESCE(suspeita_ausencia_em, %s)
                WHERE codigo_rastreio=%s""", (agora, codigo))
        versao = conn.execute("SELECT atualizado_em_portal FROM entregas WHERE codigo_rastreio=%s",
                              (codigo,)).fetchone()[0]
        enfileirar(conn, codigo, versao, agora, PRIORIDADE_NORMAL)
    return suspeitos


def confirmar_ausencia(conn: psycopg.Connection, codigo: str, agora: datetime) -> None:
    """Detalhe respondeu 404: ausência confirmada. Nunca apagamos a entrega."""
    with conn.transaction():
        conn.execute(
            """UPDATE entregas SET ausente_desde = COALESCE(ausente_desde, %s),
                   suspeita_ausencia_em = COALESCE(suspeita_ausencia_em, %s)
                WHERE codigo_rastreio=%s""", (agora, agora, codigo))
        conn.execute("DELETE FROM fila_historico WHERE codigo_rastreio=%s", (codigo,))


# ---------------- estado, eventos, verificações ----------------
def estado(conn: psycopg.Connection) -> dict[str, Any]:
    cur = conn.execute("SELECT * FROM sync_estado WHERE id = 1")
    nomes = [c.name for c in cur.description]
    return dict(zip(nomes, cur.fetchone(), strict=True))


def atualizar_estado(conn: psycopg.Connection, **campos: Any) -> None:
    if not campos:
        return
    permitidos = set(estado_colunas(conn))
    invalidos = set(campos) - permitidos
    if invalidos:
        raise ValueError(f"colunas desconhecidas: {invalidos}")
    sets = ", ".join(f"{nome} = %({nome})s" for nome in campos)  # nomes validados acima
    conn.execute(f"UPDATE sync_estado SET {sets} WHERE id = 1", campos)


_COLUNAS_ESTADO: list[str] = []


def estado_colunas(conn: psycopg.Connection) -> list[str]:
    if not _COLUNAS_ESTADO:
        cur = conn.execute("SELECT * FROM sync_estado LIMIT 0")
        _COLUNAS_ESTADO.extend(c.name for c in cur.description)
    return _COLUNAS_ESTADO


def registrar_evento(conn: psycopg.Connection, agora: datetime, nivel: str, tipo: str,
                     mensagem: str) -> None:
    conn.execute("INSERT INTO eventos (em, nivel, tipo, mensagem) VALUES (%s, %s, %s, %s)",
                 (agora, nivel, tipo, mensagem[:1000]))
    conn.execute(
        """DELETE FROM eventos WHERE id <= (SELECT max(id) FROM eventos) - %s""", (MAX_EVENTOS,))


def registrar_verificacao(conn: psycopg.Connection, tipo: str, iniciada: datetime,
                          concluida: datetime, completa: bool, escopo: str,
                          resultado: dict) -> None:
    conn.execute(
        """INSERT INTO verificacoes (tipo, iniciada_em, concluida_em, completa, escopo, resultado)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (tipo, iniciada, concluida, completa, escopo, _jsonb(resultado)))
    conn.execute(
        """DELETE FROM verificacoes WHERE tipo = %s AND id NOT IN
               (SELECT id FROM verificacoes WHERE tipo = %s ORDER BY id DESC LIMIT 50)""",
        (tipo, tipo))


def contagem_local_por_status(conn: psycopg.Connection) -> dict[str, int]:
    return dict(conn.execute(
        """SELECT status, count(*) FROM entregas WHERE ausente_desde IS NULL
            GROUP BY status""").fetchall())


def entrega_para_auditar(conn: psycopg.Connection) -> str | None:
    linha = conn.execute(
        """SELECT codigo_rastreio FROM entregas
            WHERE ausente_desde IS NULL AND historico_versao IS NOT NULL
              AND codigo_rastreio NOT IN (SELECT codigo_rastreio FROM fila_historico)
            ORDER BY historico_verificado_em NULLS FIRST, codigo_rastreio LIMIT 1""").fetchone()
    return linha[0] if linha else None


def marcar_auditada(conn: psycopg.Connection, codigo: str, agora: datetime) -> None:
    conn.execute("UPDATE entregas SET historico_verificado_em=%s WHERE codigo_rastreio=%s",
                 (agora, codigo))


def resumo_local(conn: psycopg.Connection, agora: datetime) -> dict[str, Any]:
    linha = conn.execute(
        """SELECT
             (SELECT count(*) FROM entregas WHERE ausente_desde IS NULL),
             (SELECT count(*) FROM entregas WHERE ausente_desde IS NOT NULL),
             (SELECT count(*) FROM entregas WHERE suspeita_ausencia_em IS NOT NULL
                                              AND ausente_desde IS NULL),
             (SELECT count(*) FROM fila_historico),
             (SELECT count(*) FROM fila_historico WHERE tentativas > 0),
             (SELECT min(pendente_desde) FROM fila_historico),
             (SELECT count(*) FROM entregas WHERE historico_versao IS NOT NULL),
             (SELECT count(*) FROM entregas WHERE historico_verificado_em >= %s)""",
        (agora - timedelta(hours=24),)).fetchone()
    nomes = ["entregas", "ausentes", "suspeitas", "historicos_pendentes", "tarefas_com_erro",
             "pendente_mais_antiga", "historicos_completos", "historicos_verificados_24h"]
    return dict(zip(nomes, linha, strict=True))
