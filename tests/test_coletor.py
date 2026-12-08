"""O laço do coletor de ponta a ponta (com relógio falso): sobe vazio, enche, acompanha,
sobrevive a uma queda longa do portal e não manda rajadas quando ele volta."""

from app import repositorio as repo
from app.coletor import Coletor
from tests.conftest import base_igual_ao_portal


def _rodar(coletor: Coletor, relogio, segundos: float) -> None:
    """Simula o laço de executar() por N segundos de relógio falso."""
    fim = relogio.monotonico() + segundos
    original = coletor.volta

    def volta_com_limite():
        if relogio.monotonico() >= fim:
            coletor.parar = True
            return True
        return original()

    coletor.volta = volta_com_limite
    coletor.parar = False
    coletor.executar()
    coletor.volta = original


def test_sobe_vazio_enche_e_acompanha(ambiente, relogio):
    amb = ambiente(quantidade=180)
    coletor = Coletor(amb.sync, relogio)
    _rodar(coletor, relogio, 600)
    base_igual_ao_portal(amb)
    estado = repo.estado(amb.conn)
    assert estado["fase"] == "incremental"
    assert estado["heartbeat_em"] is not None

    for _ in range(10):  # a equipe mexe no portal
        amb.mundo.nova_entrega()
        amb.mundo.avancar()
        relogio.avancar(5)
    _rodar(coletor, relogio, 120)
    base_igual_ao_portal(amb)
    assert amb.mundo.contagem_429 == 0


def test_queda_longa_do_portal_e_recuperacao_sem_rajada(ambiente, relogio):
    amb = ambiente(quantidade=60)
    coletor = Coletor(amb.sync, relogio)
    _rodar(coletor, relogio, 300)
    base_igual_ao_portal(amb)

    amb.falha("500", rota="", vezes=10_000)  # portal fora por muito tempo
    antes = amb.mundo.contagem_requisicoes
    _rodar(coletor, relogio, 3600)
    durante = amb.mundo.contagem_requisicoes - antes
    # Com circuit breaker (resfriamento até 5 min), uma hora de queda custa poucas requisições.
    assert durante < 120, durante
    assert repo.estado(amb.conn)["circuito"] in ("aberto", "meio_aberto")

    amb.mundo.falhas.clear()  # portal voltou
    amb.mundo.nova_entrega()
    _rodar(coletor, relogio, 900)
    base_igual_ao_portal(amb)
    assert repo.estado(amb.conn)["circuito"] == "fechado"
    assert amb.mundo.contagem_429 == 0  # nenhuma rajada na volta


def test_conta_nao_liberada_espera_sem_coletar(ambiente, relogio):
    amb = ambiente(quantidade=10)
    amb.mundo.liberado = False
    coletor = Coletor(amb.sync, relogio)
    _rodar(coletor, relogio, 120)
    assert amb.contar("SELECT count(*) FROM entregas") == 0
    coletor.volta()  # ao parar, a situação vira "parado"; uma volta mostra a situação viva
    assert repo.estado(amb.conn)["situacao_coletor"] == "conta_nao_liberada"
    amb.mundo.liberado = True
    _rodar(coletor, relogio, 300)
    base_igual_ao_portal(amb)


# ---------- achados da auditoria independente (08/12) ----------
def test_heartbeat_continua_durante_espera_do_portal(ambiente, relogio):
    """Uma espera longa pedida pelo portal (429, limite) não pode fazer o coletor parecer morto."""
    from datetime import timedelta

    amb = ambiente(quantidade=5)
    Coletor(amb.sync, relogio)  # liga as esperas do cliente ao heartbeat
    amb.portal.listar()
    velho = relogio.agora() - timedelta(hours=1)
    repo.atualizar_estado(amb.conn, heartbeat_em=velho)
    amb.falha("429", rota="/v2/entregas", vezes=1)  # Retry-After: 2 s
    amb.portal.listar()
    assert repo.estado(amb.conn)["heartbeat_em"] > velho


def test_parada_interrompe_espera_do_portal(ambiente, relogio):
    import pytest

    from app.portal import Interrompido

    amb = ambiente(quantidade=5)
    coletor = Coletor(amb.sync, relogio)
    amb.portal.listar()
    coletor.parar = True
    amb.falha("429", rota="/v2/entregas", vezes=1)
    with pytest.raises(Interrompido):
        amb.portal.listar()


def test_reconciliacao_que_falha_nao_repete_sem_pausa(ambiente, relogio):
    amb = ambiente(quantidade=60)
    coletor = Coletor(amb.sync, relogio)
    _rodar(coletor, relogio, 300)
    base_igual_ao_portal(amb)
    # Lista com itens sumidos (total > 0): toda reconciliação falha; o incremental e a contagem seguem.
    amb.falha("vazio", rota="/v2/entregas", vezes=100_000)
    antes = amb.contar("SELECT count(*) FROM verificacoes WHERE tipo='identidade' AND NOT completa")
    _rodar(coletor, relogio, 1800)
    tentativas = amb.contar("SELECT count(*) FROM verificacoes "
                            "WHERE tipo='identidade' AND NOT completa") - antes
    assert 1 <= tentativas <= 8, tentativas


def test_falha_persistente_na_carga_espaca_as_tentativas(ambiente, relogio):
    """Uma página da carga que vem sempre inválida não pode virar uma requisição a cada 5 s."""
    amb = ambiente(quantidade=60)
    amb.falha("vazio", rota="/v2/entregas", vezes=100_000)  # total > 0, mas sem itens
    coletor = Coletor(amb.sync, relogio)
    _rodar(coletor, relogio, 60)
    antes = amb.mundo.contagem_requisicoes
    _rodar(coletor, relogio, 1800)
    feitas = amb.mundo.contagem_requisicoes - antes
    assert feitas < 40, feitas
    assert repo.estado(amb.conn)["fase"] == "carga_inicial"  # nada avançou sem dados


def test_acesso_encerrado_consulta_o_portal_raramente(ambiente, relogio):
    """Depois do fim do acesso, a tela segue com a base; o coletor só confere a conta de vez em
    quando (o acesso poderia ser reaberto), sem manter uma sessão viva a cada 30 s."""
    amb = ambiente(quantidade=20)
    coletor = Coletor(amb.sync, relogio)
    _rodar(coletor, relogio, 300)
    amb.mundo.encerrado = True
    coletor.agenda.conta = 0  # a próxima volta confere a conta
    antes = amb.mundo.contagem_requisicoes
    _rodar(coletor, relogio, 3600)
    assert amb.mundo.contagem_requisicoes - antes <= 12
    coletor.volta()
    assert repo.estado(amb.conn)["situacao_coletor"] == "acesso_encerrado"
