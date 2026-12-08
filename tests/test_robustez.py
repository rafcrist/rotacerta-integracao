"""Casos achados na auditoria independente (08/12): cada teste reproduz um defeito real
antes da correção. Ver USO-DA-IA.md."""


import pytest

from app import repositorio as repo
from app.portal import ErroTemporario
from tests.conftest import base_igual_ao_portal


def _so_lista(amb) -> None:
    """Carga inicial só da lista: os históricos ficam todos na fila."""
    while not amb.sync.passo_carga():
        pass


def _primeira_da_fila(amb) -> str:
    return repo.proximas_tarefas(amb.conn, 1, amb.relogio.agora())[0].codigo


def _drenar(amb, voltas: int = 400) -> None:
    """Processa a fila como o coletor faria: um erro temporário interrompe o lote, e o laço
    tenta de novo depois (o relógio falso anda com as esperas)."""
    for _ in range(voltas):
        try:
            if amb.sync.processar_fila(10) == 0 and not amb.contar(
                    "SELECT count(*) FROM fila_historico WHERE proxima_tentativa_em <= %s",
                    amb.relogio.agora()):
                return
        except ErroTemporario:
            amb.relogio.avancar(5)


# ---------- achado 1: uma entrega problemática não pode travar a fila ----------
@pytest.mark.parametrize("tipo", ["500", "404_html"])
def test_detalhe_com_erro_temporario_nao_trava_a_fila(ambiente, tipo):
    amb = ambiente(quantidade=30)
    _so_lista(amb)
    ruim = _primeira_da_fila(amb)
    amb.falha(tipo, rota=f"/v2/entregas/{ruim}", vezes=10_000)
    _drenar(amb)
    sem_historico = amb.contar("SELECT count(*) FROM entregas WHERE historico_versao IS NULL "
                               "AND codigo_rastreio <> %s", ruim)
    assert sem_historico == 0, "as outras 29 entregas ficaram presas atrás da problemática"
    tarefa = amb.conn.execute("SELECT tentativas, ultimo_erro FROM fila_historico "
                              "WHERE codigo_rastreio=%s", (ruim,)).fetchone()
    assert tarefa is not None and tarefa[0] >= 1  # continua na fila, com backoff próprio


def test_detalhe_que_o_banco_recusa_nao_trava_a_fila(ambiente):
    amb = ambiente(quantidade=30)
    _so_lista(amb)
    ruim = _primeira_da_fila(amb)
    amb.falha("valor_gigante", rota=f"/v2/entregas/{ruim}", vezes=10_000)
    _drenar(amb)
    assert amb.contar("SELECT count(*) FROM entregas WHERE historico_versao IS NULL "
                      "AND codigo_rastreio <> %s", ruim) == 0
    erro = amb.conn.execute("SELECT ultimo_erro FROM fila_historico WHERE codigo_rastreio=%s",
                            (ruim,)).fetchone()
    assert erro and "banco" in erro[0]


# ---------- achado 2: um item que o Postgres recusa não pode travar a página ----------
def test_item_que_o_banco_recusa_nao_trava_a_carga(ambiente):
    amb = ambiente(quantidade=60)
    amb.falha("valor_gigante", rota="/v2/entregas", vezes=1)  # 1º item da 1ª página
    amb.carga_completa(max_voltas=20)
    assert repo.estado(amb.conn)["fase"] == "incremental", "a carga ficou presa na página"
    assert amb.contar("SELECT count(*) FROM entregas") == 59
    amb.sync.reconciliar()  # a reconciliação traz a que ficou de fora
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


# ---------- achado 5: um "portal vazio" de uma resposta só não vira 3000 suspeitas ----------
def test_total_zerado_numa_resposta_nao_gera_suspeitas(ambiente):
    amb = ambiente(quantidade=60)
    amb.carga_completa()
    amb.falha("zerado", rota="/v2/entregas", vezes=1)
    amb.sync.reconciliar()  # a página é pedida de novo e vem certa
    assert amb.contar("SELECT count(*) FROM entregas WHERE suspeita_ausencia_em IS NOT NULL") == 0
    assert amb.contar("SELECT count(*) FROM fila_historico") == 0


def test_queda_persistente_do_total_nao_marca_ausencias(ambiente):
    amb = ambiente(quantidade=60)
    amb.carga_completa()
    amb.falha("zerado", rota="/v2/entregas", vezes=10_000)
    with pytest.raises(ErroTemporario):
        amb.sync.reconciliar()
    assert amb.contar("SELECT count(*) FROM entregas WHERE suspeita_ausencia_em IS NOT NULL") == 0


# ---------- reconciliação longa sobrevive a falhas esporádicas de uma página ----------
def test_reconciliacao_repete_a_pagina_que_falhou(ambiente):
    amb = ambiente(quantidade=160)
    amb.carga_completa()
    # 4 respostas 500 seguidas esgotam as tentativas de UMA requisição
    amb.falha("500", rota="/v2/entregas", vezes=4)
    resultado = amb.sync.reconciliar()
    assert resultado["identidade"]["ok"]


# ---------- achado 9: 404 só confirma ausência de quem já era suspeito ----------
def test_404_sem_suspeita_nao_marca_ausente(ambiente):
    amb = ambiente(quantidade=10)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    guardada = amb.mundo.entregas.pop(codigo)
    with amb.conn.transaction():
        repo.enfileirar(amb.conn, codigo, amb.relogio.agora(), amb.relogio.agora(), 0)
    amb.sync.processar_fila(10)  # 404 sem reconciliação antes: não é prova de remoção
    assert amb.contar("SELECT count(*) FROM entregas WHERE ausente_desde IS NOT NULL") == 0
    assert amb.contar("SELECT count(*) FROM fila_historico WHERE codigo_rastreio=%s", codigo) == 1
    amb.mundo.entregas[codigo] = guardada


def test_404_json_fora_do_formato_do_portal_nao_e_prova(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=1)
    # rota inexistente: o servidor responde 404 em JSON, mas sem o formato {erro, mensagem}
    with pytest.raises(ErroTemporario):
        amb.portal._requisitar("GET", "/v2/rota-que-nao-existe")


# ---------- achado 8: o código vai codificado na URL ----------


# ---------- achado 10: campos extras dentro de destinatario/origem não mudam a versão ----------


# ---------- achado 12a: conflito de mesma versão vai como prioridade e gera evento ----------
