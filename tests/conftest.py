"""Infraestrutura de testes.

- Banco: PostgreSQL real (serviço do Compose), esquema aplicado e tabelas limpas a cada teste.
- Portal: o portal falso rodando EM MEMÓRIA (TestClient), com o MESMO relógio falso do coletor:
  quando o coletor "dorme", o tempo do portal também anda. Nenhum teste espera de verdade.
- Falhas de rede (timeout, conexão caindo) são simuladas por um transporte HTTP que embrulha o
  portal falso, porque elas acontecem "fora" da aplicação web.
"""

import os
import random

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.db import aplicar_esquema, conectar
from app.portal import PortalClient
from app.relogio import RelogioFalso
from portal_falso.app import criar_app

DATABASE_URL = os.environ.get("DATABASE_URL", "")
LOGIN, SENHA = "teste", "segredo-teste"


@pytest.fixture
def conn():
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL não definido (rode via docker compose --profile testes)")
    c = conectar(DATABASE_URL)
    aplicar_esquema(c)
    c.execute("TRUNCATE ocorrencias, fila_historico, entregas, eventos, verificacoes")
    c.execute("DELETE FROM sync_estado")
    c.execute("INSERT INTO sync_estado (id) VALUES (1)")
    yield c
    c.close()


@pytest.fixture
def relogio():
    return RelogioFalso()


class TransporteComFalhas(httpx.BaseTransport):
    """Embrulha o transporte do portal falso e injeta falhas de REDE sob demanda."""

    def __init__(self, interno: httpx.BaseTransport) -> None:
        self.interno = interno
        self.falhas: list[tuple[str, str]] = []  # (prefixo do caminho, "timeout" | "conexao")
        self.caminhos: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        caminho = request.url.path
        self.caminhos.append(f"{request.method} {caminho}")
        for i, (prefixo, tipo) in enumerate(self.falhas):
            if caminho.startswith(prefixo):
                self.falhas.pop(i)
                if tipo == "timeout":
                    raise httpx.ReadTimeout("simulado", request=request)
                raise httpx.RemoteProtocolError("conexão caiu (simulado)", request=request)
        return self.interno.handle_request(request)


class Ambiente:
    """Portal falso + cliente + sincronizador, tudo ligado ao mesmo relógio falso."""

    def __init__(self, conn, relogio, quantidade=0, **opcoes):
        self.app = criar_app(relogio=relogio, quantidade=quantidade, login=LOGIN, senha=SENHA,
                             **opcoes)
        self.mundo = self.app.state.mundo
        self.test_client = TestClient(self.app, base_url="http://portal")
        self.transporte = TransporteComFalhas(self.test_client._transport)
        self.test_client._transport = self.transporte
        self.eventos: list[tuple[str, str, str]] = []
        self.relogio = relogio
        self.conn = conn
        self.cfg = Config(database_url=DATABASE_URL, base_url="http://portal", login=LOGIN,
                          senha=SENHA)
        self.portal = self.novo_cliente()
        from app.sync import Sincronizador  # import tardio: só os testes de sincronização usam

        self.sync = Sincronizador(conn, self.portal, relogio, self.cfg) if conn else None

    def novo_cliente(self, senha=SENHA) -> PortalClient:
        return PortalClient("http://portal", LOGIN, senha, self.relogio, http=self.test_client,
                            ao_evento=lambda *e: self.eventos.append(e),
                            aleatorio=random.Random(1))

    def falha(self, tipo: str, rota: str = "", vezes: int = 1, segundos: float = 0) -> None:
        self.test_client.post("/_controle/falha",
                              json={"tipo": tipo, "rota": rota, "vezes": vezes, "segundos": segundos})

    def falha_rede(self, tipo: str, rota: str = "/api/_/v2", vezes: int = 1) -> None:
        self.transporte.falhas.extend([(rota, tipo)] * vezes)

    def carga_completa(self, max_voltas: int = 10_000) -> None:
        """Roda a carga inicial e esvazia a fila (como o coletor faria)."""
        for _ in range(max_voltas):
            terminou = self.sync.passo_carga()
            self.sync.processar_fila(10)
            if terminou:
                break
        self.esvaziar_fila()

    def esvaziar_fila(self, max_voltas: int = 10_000) -> None:
        for _ in range(max_voltas):
            if self.sync.processar_fila(50) == 0:
                return

    def contar(self, sql: str, *args) -> int:
        return self.conn.execute(sql, args).fetchone()[0]


@pytest.fixture
def ambiente(conn, relogio):
    def fabricar(quantidade=0, **opcoes) -> Ambiente:
        return Ambiente(conn, relogio, quantidade, **opcoes)
    return fabricar


@pytest.fixture
def ambiente_sem_banco(relogio):
    def fabricar(quantidade=0, **opcoes) -> Ambiente:
        return Ambiente(None, relogio, quantidade, **opcoes)
    return fabricar


def base_igual_ao_portal(amb: Ambiente) -> None:
    """Afirma que a base local é IGUAL ao portal falso: códigos, campos principais e históricos."""
    mundo = amb.mundo
    locais = {r[0]: r for r in amb.conn.execute(
        """SELECT codigo_rastreio, status, atualizado_em_portal FROM entregas
            WHERE ausente_desde IS NULL""").fetchall()}
    assert set(locais) == set(mundo.entregas), "conjuntos de códigos diferentes"
    for codigo, entrega in mundo.entregas.items():
        assert locais[codigo][1] == entrega["status"], codigo
        ocorrencias = amb.conn.execute(
            "SELECT tipo, descricao FROM ocorrencias WHERE codigo_rastreio=%s ORDER BY seq",
            (codigo,)).fetchall()
        assert [tuple(o) for o in ocorrencias] == [
            (o["tipo"], o["descricao"]) for o in entrega["ocorrencias"]], codigo
    duplicadas = amb.contar(
        "SELECT count(*) FROM (SELECT codigo_rastreio, seq FROM ocorrencias "
        "GROUP BY 1, 2 HAVING count(*) > 1) d")
    assert duplicadas == 0


