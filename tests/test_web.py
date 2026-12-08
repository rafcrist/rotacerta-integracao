"""Interface: lê com o papel SOMENTE LEITURA e continua útil com o portal ou o coletor fora."""

import os
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import repositorio as repo
from app.web.main import app
from app.web.saude import derivar

WEB_URL = os.environ.get("WEB_DATABASE_URL", "")


@pytest.fixture
def web(conn, monkeypatch):
    if not WEB_URL:
        pytest.skip("WEB_DATABASE_URL não definido")
    monkeypatch.setenv("DATABASE_URL", WEB_URL)
    return TestClient(app)


@pytest.fixture
def base_cheia(ambiente):
    amb = ambiente(quantidade=45)
    amb.carga_completa()
    repo.atualizar_estado(amb.conn, heartbeat_em=datetime.now(UTC), situacao_coletor="operacional",
                          situacao_portal="ok", ultimo_incremental_ok_em=datetime.now(UTC))
    return amb


def test_lista_filtro_e_paginacao_combinados(web, base_cheia):
    status = "aguardando_coleta"
    total = base_cheia.contar("SELECT count(*) FROM entregas WHERE status=%s", status)
    resposta = web.get("/", params={"status": status})
    assert resposta.status_code == 200
    assert f"{total} encontrada(s)" in resposta.text
    pagina2 = web.get("/", params={"pagina": 2})
    assert "Página 2 de 3" in pagina2.text
    assert 'href="/?status=&busca=&pagina=3"' in pagina2.text
    # filtro + paginação: os links da página mantêm o status escolhido
    base_cheia.conn.execute("UPDATE entregas SET status='entregue'")
    filtrada = web.get("/", params={"status": "entregue", "pagina": 2})
    assert "Página 2 de 3" in filtrada.text
    assert 'href="/?status=entregue&busca=&pagina=1"' in filtrada.text


def test_busca_por_codigo_e_nota_fiscal(web, base_cheia):
    entrega = next(iter(base_cheia.mundo.entregas.values()))
    por_codigo = web.get("/", params={"busca": entrega["codigo_rastreio"][2:8].lower()})
    assert entrega["codigo_rastreio"] in por_codigo.text
    por_nf = web.get("/", params={"busca": entrega["nota_fiscal"]})
    assert entrega["codigo_rastreio"] in por_nf.text


def test_detalhe_mostra_campos_e_historico(web, base_cheia):
    entrega = next(iter(base_cheia.mundo.entregas.values()))
    pagina = web.get(f"/entregas/{entrega['codigo_rastreio']}")
    assert pagina.status_code == 200
    for texto in (entrega["nota_fiscal"], entrega["pedido_cliente"], entrega["origem"]["cidade"],
                  entrega["ocorrencias"][-1]["descricao"], "Valor do frete", "canal_venda"):
        assert texto in pagina.text


def test_detalhe_inexistente_e_404_amigavel(web, base_cheia):
    assert web.get("/entregas/RCNAOEXISTE").status_code == 404


def test_status_desconhecido_aparece_cru(web, ambiente):
    amb = ambiente(quantidade=2)
    codigo = next(iter(amb.mundo.entregas))
    amb.mundo.entregas[codigo]["status"] = "em_quarentena"
    amb.carga_completa()
    assert "em_quarentena" in web.get("/").text


def test_portal_fora_mas_dados_locais_disponiveis(web, base_cheia):
    repo.atualizar_estado(base_cheia.conn, situacao_portal="fora", circuito="aberto",
                          heartbeat_em=datetime.now(UTC),
                          ultimo_incremental_ok_em=datetime.now(UTC) - timedelta(minutes=12))
    pagina = web.get("/")
    assert pagina.status_code == 200
    assert "Portal indisponível" in pagina.text
    assert "há 12 min" in pagina.text  # idade dos dados à vista
    assert base_cheia.contar("SELECT count(*) FROM entregas") == 45


def test_coletor_parado_nao_aparece_como_saudavel(web, base_cheia):
    repo.atualizar_estado(base_cheia.conn, situacao_coletor="operacional",
                          heartbeat_em=datetime.now(UTC) - timedelta(minutes=5))
    assert "Coletor indisponível" in web.get("/").text


def test_pagina_de_saude_mostra_os_niveis(web, base_cheia):
    base_cheia.sync.verificar_contagem()
    base_cheia.sync.reconciliar()
    pagina = web.get("/saude")
    assert pagina.status_code == 200
    for texto in ("1 · Contagem", "2 · Identidade", "3 · Conteúdo", "sem divergências", "Circuit breaker"):
        assert texto in pagina.text


def test_fragmentos_para_atualizacao_automatica(web, base_cheia):
    assert web.get("/fragmentos/lista", params={"status": "entregue"}).status_code == 200
    assert "Entregas na base" in web.get("/fragmentos/faixa").text


def test_web_nao_consegue_escrever(base_cheia):
    if not WEB_URL:
        pytest.skip("WEB_DATABASE_URL não definido")
    with psycopg.connect(WEB_URL, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM entregas")


def test_banco_fora_mostra_erro_amigavel(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://ninguem:x@127.0.0.1:1/nada")
    resposta = TestClient(app).get("/")
    assert resposta.status_code == 503
    assert "Banco de dados indisponível" in resposta.text


def test_conteudo_do_portal_e_escapado(web, ambiente):
    amb = ambiente(quantidade=1)
    entrega = next(iter(amb.mundo.entregas.values()))
    entrega["destinatario"]["nome"] = "<script>alert(1)</script>"
    amb.carga_completa()
    texto = web.get("/").text
    assert "<script>alert(1)</script>" not in texto
    assert "&lt;script&gt;" in texto


# ---------- derivação da situação (função pura) ----------
AGORA = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
BASE = {"heartbeat_em": AGORA, "situacao_coletor": "operacional", "situacao_portal": "ok",
        "circuito": "fechado", "fase": "incremental", "ultimo_incremental_ok_em": AGORA}


@pytest.mark.parametrize("mudancas, esperado", [
    ({}, "operacional"),
    ({"heartbeat_em": None}, "inicializando"),
    ({"heartbeat_em": AGORA - timedelta(minutes=2)}, "coletor_indisponivel"),
    ({"situacao_coletor": "acesso_encerrado"}, "acesso_encerrado"),
    ({"situacao_portal": "manutencao"}, "manutencao"),
    ({"circuito": "aberto"}, "portal_indisponivel"),
    ({"fase": "carga_inicial", "carga_pagina": 3, "carga_total_paginas": 62}, "sincronizando"),
    ({"situacao_portal": "limitando"}, "limitando"),
    ({"ultimo_incremental_ok_em": AGORA - timedelta(minutes=10)}, "dados_desatualizados"),
    ({"situacao_coletor": "credenciais_invalidas"}, "credenciais_invalidas"),
])
def test_derivar_situacao(mudancas, esperado):
    resumo = {"historicos_pendentes": 0}
    assert derivar({**BASE, **mudancas}, resumo, AGORA).codigo == esperado


def test_historicos_pendentes_nao_e_operacional():
    assert derivar(BASE, {"historicos_pendentes": 3}, AGORA).codigo == "historicos_pendentes"
