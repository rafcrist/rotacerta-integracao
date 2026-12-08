"""Interface web: SOMENTE LEITURA. Nunca chama o portal; lê o PostgreSQL com o papel rc_web.

Assim a tela continua funcionando com o portal fora do ar (mostrando a idade dos dados).
"""

import os
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

from app.web.saude import derivar, humano

BRT = timezone(timedelta(hours=-3))  # o Brasil não tem horário de verão desde 2019
POR_PAGINA = 20
STATUS_ROTULOS = {
    "aguardando_coleta": "Aguardando coleta",
    "coletada": "Coletada",
    "em_transferencia": "Em transferência",
    "em_rota_entrega": "Saiu para entrega",
    "entregue": "Entregue",
    "ocorrencia": "Com ocorrência",
    "devolvida": "Devolvida",
    "cancelada": "Cancelada",
}
PASTA = Path(__file__).parent

app = FastAPI(title="Entregas", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=PASTA / "static"), name="static")
templates = Jinja2Templates(directory=PASTA / "templates")  # autoescape ligado (HTML seguro)


# ---------------- filtros de apresentação ----------------
def _hora(valor: datetime | None, com_data: bool = True) -> str:
    if valor is None:
        return "—"
    local = valor.astimezone(BRT)
    return local.strftime("%d/%m/%Y %H:%M" if com_data else "%H:%M:%S")


def _data(valor) -> str:
    return valor.strftime("%d/%m/%Y") if valor else "—"


def _dinheiro(valor: Decimal | None) -> str:
    if valor is None:
        return "—"
    texto = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {texto}"


def _numero(valor) -> str:
    """Números no formato brasileiro: 1.234 (inteiros) e 1.234,56 (decimais)."""
    if valor is None:
        return "—"
    if isinstance(valor, int):
        return f"{valor:,}".replace(",", ".")
    return f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _ha(valor: datetime | None) -> str:
    if valor is None:
        return "nunca"
    return "há " + humano(datetime.now(UTC) - valor)


templates.env.filters.update(hora=_hora, data=_data, dinheiro=_dinheiro, numero=_numero, ha=_ha,
                             rotulo=lambda s: STATUS_ROTULOS.get(s, s))
templates.env.globals["STATUS_ROTULOS"] = STATUS_ROTULOS


# ---------------- acesso ao banco ----------------
def _conectar() -> psycopg.Connection:
    conn = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=3,
                           row_factory=dict_row)
    conn.read_only = True
    return conn


class BancoIndisponivel(Exception):
    pass


class AindaSemDados(Exception):
    pass


def _consultar(funcao, *args):
    try:
        with _conectar() as conn:
            return funcao(conn, *args)
    except psycopg.errors.UndefinedTable as erro:
        raise AindaSemDados() from erro
    except psycopg.OperationalError as erro:
        raise BancoIndisponivel() from erro


@app.exception_handler(BancoIndisponivel)
async def _banco_fora(request: Request, _erro: BancoIndisponivel):
    return templates.TemplateResponse(request, "erro.html", {
        "titulo": "Banco de dados indisponível",
        "mensagem": "A interface não conseguiu ler a base local. Ela volta sozinha assim que o "
                    "banco responder."}, status_code=503)


@app.exception_handler(AindaSemDados)
async def _sem_dados(request: Request, _erro: AindaSemDados):
    return templates.TemplateResponse(request, "erro.html", {
        "titulo": "Inicializando",
        "mensagem": "O coletor ainda está criando a base. Esta página se atualiza sozinha."},
        status_code=503)


# ---------------- consultas ----------------
def _filtros_sql(status: str, busca: str) -> tuple[str, list[Any]]:
    condicoes, parametros = [], []
    if status:
        condicoes.append("status = %s")
        parametros.append(status)
    if busca:
        termo = busca.strip()
        condicoes.append("(codigo_rastreio ILIKE %s OR nota_fiscal = %s "
                         "OR lower(destinatario_nome) LIKE %s)")
        parametros += [f"%{termo}%", termo, f"%{termo.lower()}%"]
    where = ("WHERE " + " AND ".join(condicoes)) if condicoes else ""
    return where, parametros


def consultar_lista(conn, status: str, busca: str, pagina: int) -> dict[str, Any]:
    where, parametros = _filtros_sql(status, busca)
    total = conn.execute(f"SELECT count(*) AS n FROM entregas {where}", parametros).fetchone()["n"]
    paginas = max(1, (total + POR_PAGINA - 1) // POR_PAGINA)
    pagina = min(max(1, pagina), paginas)
    itens = conn.execute(
        f"""SELECT codigo_rastreio, nota_fiscal, destinatario_nome, destinatario_cidade,
                   destinatario_uf, status, previsao_entrega, atualizado_em_portal,
                   historico_versao IS NULL OR historico_versao < atualizado_em_portal
                       AS historico_pendente,
                   ausente_desde, suspeita_ausencia_em
              FROM entregas {where}
             ORDER BY criado_em_portal DESC, codigo_rastreio
             LIMIT %s OFFSET %s""", [*parametros, POR_PAGINA, (pagina - 1) * POR_PAGINA]).fetchall()
    contagem = conn.execute(
        """SELECT status, count(*) AS n FROM entregas GROUP BY status ORDER BY status""").fetchall()
    return {"itens": itens, "total": total, "pagina": pagina, "paginas": paginas,
            "contagem_status": contagem}


def consultar_saude(conn) -> dict[str, Any]:
    estado = conn.execute("SELECT * FROM sync_estado WHERE id = 1").fetchone() or {}
    agora = datetime.now(UTC)
    resumo = conn.execute(
        """SELECT
             (SELECT count(*) FROM entregas WHERE ausente_desde IS NULL) AS entregas,
             (SELECT count(*) FROM entregas WHERE ausente_desde IS NOT NULL) AS ausentes,
             (SELECT count(*) FROM entregas WHERE suspeita_ausencia_em IS NOT NULL
                AND ausente_desde IS NULL) AS suspeitas,
             (SELECT count(*) FROM fila_historico) AS historicos_pendentes,
             (SELECT count(*) FROM fila_historico WHERE tentativas > 0) AS tarefas_com_erro,
             (SELECT min(pendente_desde) FROM fila_historico) AS pendente_mais_antiga,
             (SELECT count(*) FROM entregas WHERE historico_versao IS NOT NULL) AS historicos_completos,
             (SELECT count(*) FROM entregas WHERE historico_verificado_em >= %s)
                AS historicos_verificados_24h""", (agora - timedelta(hours=24),)).fetchone()
    verificacoes = {
        tipo: conn.execute(
            """SELECT * FROM verificacoes WHERE tipo = %s ORDER BY id DESC LIMIT 1""",
            (tipo,)).fetchone()
        for tipo in ("contagem", "identidade", "conteudo", "auditoria_historico")}
    ultima_identidade_completa = conn.execute(
        """SELECT * FROM verificacoes WHERE tipo='identidade' AND completa
            ORDER BY id DESC LIMIT 1""").fetchone()
    eventos = conn.execute(
        "SELECT em, nivel, tipo, mensagem FROM eventos ORDER BY id DESC LIMIT 25").fetchall()
    situacao = derivar(estado, resumo, agora)
    eta = _estimativa(estado, resumo, agora)
    return {"estado": estado, "resumo": resumo, "verificacoes": verificacoes,
            "identidade_completa": ultima_identidade_completa, "eventos": eventos,
            "situacao": situacao, "eta": eta, "agora": agora}


def _estimativa(estado: dict, resumo: dict, agora: datetime) -> str | None:
    """ETA pelo ritmo OBSERVADO desde que o coletor iniciou (estimativa, não promessa)."""
    iniciado = estado.get("iniciado_em")
    feitas = estado.get("requisicoes_total") or 0
    if not iniciado or feitas < 20:
        return None
    ritmo = feitas / max(1.0, (agora - iniciado).total_seconds())  # requisições por segundo
    faltam = resumo["historicos_pendentes"]
    if estado.get("fase") == "carga_inicial" and estado.get("carga_total_paginas"):
        faltam += max(0, estado["carga_total_paginas"] - estado["carga_pagina"] + 1)
        # cada página nova também traz ~50 históricos para a fila
        faltam += max(0, estado["carga_total_paginas"] - estado["carga_pagina"] + 1) * 50
    if faltam == 0:
        return None
    return f"~{humano(timedelta(seconds=faltam / ritmo))} (≈{ritmo * 60:.0f} req/min observadas)"


def consultar_detalhe(conn, codigo: str) -> dict[str, Any] | None:
    entrega = conn.execute("SELECT * FROM entregas WHERE codigo_rastreio = %s",
                           (codigo,)).fetchone()
    if entrega is None:
        return None
    ocorrencias = conn.execute(
        """SELECT seq, tipo, descricao, local, ocorrido_em FROM ocorrencias
            WHERE codigo_rastreio = %s ORDER BY seq DESC""", (codigo,)).fetchall()
    tarefa = conn.execute("SELECT * FROM fila_historico WHERE codigo_rastreio = %s",
                          (codigo,)).fetchone()
    conhecidos = {"codigo_rastreio", "nota_fiscal", "pedido_cliente", "destinatario", "origem",
                  "peso_kg", "volumes", "valor_mercadoria", "valor_frete", "status",
                  "previsao_entrega", "entregue_em", "criado_em", "atualizado_em",
                  "ultima_ocorrencia"}
    extras = {k: v for k, v in (entrega["dados_brutos"] or {}).items() if k not in conhecidos}
    return {"e": entrega, "ocorrencias": ocorrencias, "tarefa": tarefa, "extras": extras}


# ---------------- rotas ----------------
@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def lista(request: Request, status: str = "", busca: str = "",
          pagina: int = Query(1, ge=1)):
    dados = _consultar(consultar_lista, status, busca, pagina)
    saude = _consultar(consultar_saude)
    return templates.TemplateResponse(request, "lista.html", {
        **dados, "status": status, "busca": busca, "saude": saude})


@app.get("/fragmentos/lista", response_class=HTMLResponse)
def fragmento_lista(request: Request, status: str = "", busca: str = "",
                    pagina: int = Query(1, ge=1)):
    dados = _consultar(consultar_lista, status, busca, pagina)
    return templates.TemplateResponse(request, "_tabela.html", {
        **dados, "status": status, "busca": busca})


@app.get("/fragmentos/faixa", response_class=HTMLResponse)
def fragmento_faixa(request: Request):
    return templates.TemplateResponse(request, "_faixa.html", {"saude": _consultar(consultar_saude)})


@app.get("/entregas/{codigo}", response_class=HTMLResponse)
def detalhe(request: Request, codigo: str):
    dados = _consultar(consultar_detalhe, codigo)
    saude = _consultar(consultar_saude)
    if dados is None:
        return templates.TemplateResponse(request, "erro.html", {
            "titulo": "Entrega não encontrada",
            "mensagem": f"Não há entrega com o código {codigo} na base local.",
            "saude": saude}, status_code=404)
    return templates.TemplateResponse(request, "detalhe.html", {**dados, "saude": saude})


@app.get("/entregas/{codigo}/versao")
def versao_entrega(codigo: str):
    """Usado pela página de detalhe para avisar "há dados novos" sem recarregar sozinha."""
    def consulta(conn):
        return conn.execute(
            """SELECT atualizado_em_portal, historico_versao FROM entregas
                WHERE codigo_rastreio = %s""", (codigo,)).fetchone()
    linha = _consultar(consulta)
    if not linha:
        return JSONResponse({"versao": None})
    return {"versao": f"{linha['atualizado_em_portal'].isoformat()}|{linha['historico_versao']}"}


@app.get("/saude", response_class=HTMLResponse)
def pagina_saude(request: Request):
    return templates.TemplateResponse(request, "saude.html", {"saude": _consultar(consultar_saude)})
