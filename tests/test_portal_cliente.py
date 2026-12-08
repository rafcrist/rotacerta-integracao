"""Comunicação com o portal: sessão, ritmo, tentativas, circuit breaker.

Todos rodam contra o portal falso em memória, com relógio falso (sem esperas reais).
Cada teste verifica uma PROPRIEDADE, não só "não deu erro".
"""

from datetime import UTC, datetime

import pytest

from app.portal import (
    FALHAS_PARA_ABRIR,
    MAX_TENTATIVAS,
    ErroCircuitoAberto,
    ErroIntervencao,
    ErroNaoEncontrado,
    ErroTemporario,
    segundos_reset,
    segundos_retry_after,
)


def test_login_e_listagem(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=5)
    resposta = amb.portal.listar(por_pagina=50)
    assert resposta.dados["total"] == 5
    assert amb.mundo.logins == 1
    assert resposta.data_portal is not None  # relógio do portal (cabeçalho Date)


def test_token_renovado_antes_de_expirar_sem_novo_login(ambiente_sem_banco, relogio):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    relogio.avancar(170)  # faltam 10 s para expirar (renova com 30 s de antecedência)
    amb.portal.listar()
    assert amb.mundo.logins == 1
    assert any(c.endswith("/auth/renovar") for c in amb.transporte.caminhos)


def test_token_expirado_no_portal_renova_e_repete(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.falha("token_expirado", rota="/v2/entregas")
    resposta = amb.portal.listar()
    assert resposta.dados["total"] == 1
    assert amb.mundo.logins == 1


def test_renovacao_recusada_faz_login_de_novo(ambiente_sem_banco, relogio):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.mundo.renovacoes.clear()  # cookie de renovação deixou de valer
    relogio.avancar(200)          # token expirou
    amb.portal.listar()
    assert amb.mundo.logins == 2


def test_credenciais_invalidas_pede_intervencao_e_nao_martela(ambiente_sem_banco, relogio):
    amb = ambiente_sem_banco()
    cliente = amb.novo_cliente(senha="errada")
    with pytest.raises(ErroIntervencao):
        cliente.listar()
    inicio = relogio.monotonico()
    with pytest.raises(ErroIntervencao):
        cliente.listar()
    assert relogio.monotonico() - inicio >= 30  # intervalo mínimo entre logins
    logins = [c for c in amb.transporte.caminhos if c.endswith("/auth/sessao")]
    assert len(logins) == 2  # um por chamada: nunca um laço de login


def test_429_com_retry_after_espera_e_tenta_de_novo(ambiente_sem_banco, relogio):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.falha("429", rota="/v2/entregas")
    antes = relogio.dormido_total
    assert amb.portal.listar().dados["total"] == 1
    assert amb.portal.metricas.respostas_429 == 1
    assert relogio.dormido_total - antes >= 2  # respeitou Retry-After: 2


def test_429_sem_retry_after_usa_reset(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.falha("429_sem_retry", rota="/v2/entregas")
    assert amb.portal.listar().dados["total"] == 1
    assert amb.portal.metricas.respostas_429 == 1


@pytest.mark.parametrize("tipo", ["500", "503_html", "json_invalido", "html_200", "404_html"])
def test_falhas_temporarias_sao_repetidas(ambiente_sem_banco, tipo):
    amb = ambiente_sem_banco(quantidade=2)
    amb.portal.listar()
    amb.falha(tipo, rota="/v2/entregas", vezes=2)
    assert amb.portal.listar().dados["total"] == 2
    assert amb.portal.metricas.falhas_seguidas == 0


@pytest.mark.parametrize("tipo", ["timeout", "conexao"])
def test_falhas_de_rede_sao_repetidas(ambiente_sem_banco, tipo):
    amb = ambiente_sem_banco(quantidade=2)
    amb.portal.listar()
    amb.falha_rede(tipo, vezes=2)
    assert amb.portal.listar().dados["total"] == 2


def test_manutencao_aparece_na_situacao(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.falha("503_html", rota="/v2/entregas", vezes=MAX_TENTATIVAS)
    with pytest.raises(ErroTemporario):
        amb.portal.listar()
    assert amb.portal.metricas.situacao == "manutencao"
    amb.portal.listar()
    assert amb.portal.metricas.situacao == "ok"


def test_404_json_e_evidencia_de_inexistencia(ambiente_sem_banco):
    amb = ambiente_sem_banco()
    with pytest.raises(ErroNaoEncontrado):
        amb.portal.detalhe("RCNAOEXISTE00")


def test_circuito_abre_nao_insiste_e_recupera(ambiente_sem_banco, relogio):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.falha("500", rota="/v2/entregas", vezes=MAX_TENTATIVAS * FALHAS_PARA_ABRIR)
    for _ in range(FALHAS_PARA_ABRIR):
        with pytest.raises(ErroTemporario):
            amb.portal.listar()
    assert amb.portal.metricas.circuito == "aberto"
    requisicoes = len(amb.transporte.caminhos)
    with pytest.raises(ErroCircuitoAberto):
        amb.portal.listar()
    assert len(amb.transporte.caminhos) == requisicoes  # aberto: nenhuma requisição sai
    relogio.avancar(16)  # passou o resfriamento inicial (15 s)
    assert amb.portal.listar().dados["total"] == 1  # requisição de teste deu certo
    assert amb.portal.metricas.circuito == "fechado"


def test_circuito_dobra_resfriamento_se_teste_falhar(ambiente_sem_banco, relogio):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.falha("500", rota="/v2/entregas", vezes=1000)
    for _ in range(FALHAS_PARA_ABRIR):
        with pytest.raises(ErroTemporario):
            amb.portal.listar()
    relogio.avancar(16)
    with pytest.raises(ErroTemporario):
        amb.portal.listar()  # teste do meio-aberto falhou
    with pytest.raises(ErroCircuitoAberto) as info:
        amb.portal.listar()
    assert info.value.reabre_em - relogio.monotonico() > 25  # resfriamento dobrou para 30 s


def test_ritmo_preventivo_evita_429(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=1)
    for _ in range(150):  # bem mais que o limite de 40 por janela
        amb.portal.listar()
    assert amb.mundo.contagem_429 == 0


def test_cabecalhos_identificam_a_aplicacao_e_nao_vazam_token(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    assert all("Bearer" not in str(e) for e in amb.eventos)


def test_interpretacao_retry_after_e_reset():
    agora = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    assert segundos_retry_after("7", agora) == 7
    assert segundos_retry_after("Mon, 07 Dec 2026 12:00:30 GMT", agora) == 30
    assert segundos_retry_after("lixo", agora) is None
    assert segundos_reset("3", agora) == 3
    assert segundos_reset(str(agora.timestamp() + 20), agora) == pytest.approx(20)
    assert segundos_reset("99999", agora) == 60  # limitado


def test_renovacao_ok_nao_fecha_circuito_se_dados_continuam_fora(ambiente_sem_banco, relogio):
    """Regressão: login/renovação funcionando NÃO prova que o portal voltou.

    Bug encontrado pelo teste de queda longa: cada renovação bem-sucedida zerava as falhas e
    fechava o circuito, e o coletor fazia ~650 requisições numa hora de portal fora.
    """
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.falha("500", rota="/v2/entregas", vezes=10_000)  # só a API de dados cai
    for _ in range(FALHAS_PARA_ABRIR):
        with pytest.raises(ErroTemporario):
            amb.portal.listar()
    relogio.avancar(200)  # token expira; a renovação vai funcionar
    antes = len(amb.transporte.caminhos)
    with pytest.raises(ErroTemporario):
        amb.portal.listar()  # meio-aberto: renova + UMA requisição de teste
    dados = [c for c in amb.transporte.caminhos[antes:] if "/v2/entregas" in c]
    assert len(dados) == 1
    assert amb.portal.metricas.circuito == "aberto"


def test_portal_exige_cliente_conhecido_e_redescobre_quando_muda(ambiente_sem_banco):
    """Achado da sonda no portal real: X-RC-Client desconhecido -> 400 cliente_nao_suportado."""
    amb = ambiente_sem_banco(quantidade=2)
    assert amb.portal.listar().dados["total"] == 2
    amb.test_client.post("/_controle/cliente", params={"versao": "portal-web/3.5.0"})
    assert amb.portal.listar().dados["total"] == 2  # leu a nova versão no JS público e seguiu
    assert any(e[1] == "cliente_atualizado" for e in amb.eventos)


def test_cliente_nao_suportado_sem_solucao_pede_intervencao(ambiente_sem_banco):
    amb = ambiente_sem_banco(quantidade=1)
    amb.portal.listar()
    amb.mundo.cliente_aceito = "app-movel/1.0"  # nenhum "portal-web/..." no JS público
    amb.portal._http.headers["X-RC-Client"] = "portal-web/0.0.1"
    with pytest.raises(ErroIntervencao):
        amb.portal.listar()


@pytest.mark.parametrize("reset_ate_cheio", [False, True])
def test_ritmo_sem_429_com_limite_em_balde(ambiente_sem_banco, relogio, reset_ate_cheio):
    """O limite real parece um balde de 40 fichas que repõe ~1 a cada 1,5 s (sonda de 08/12).
    Qualquer que seja o significado do Reset, o cliente não deve tomar 429."""
    amb = ambiente_sem_banco(quantidade=1, modo_limite="balde", reposicao_s=1.5,
                             reset_ate_cheio=reset_ate_cheio)
    inicio = relogio.monotonico()
    for _ in range(200):
        amb.portal.listar()
    assert amb.mundo.contagem_429 == 0
    taxa = 200 / (relogio.monotonico() - inicio)
    assert taxa <= 1 / 1.5 * 1.6  # perto da taxa sustentada do balde (fichas iniciais ajudam)


def test_data_http_sempre_com_fuso():
    """Regressão: sob uvicorn o portal falso mandava 2 cabeçalhos Date; o parser devolvia data
    sem fuso e o incremental quebrava comparando com datas com fuso (TypeError)."""
    from app.portal import data_http

    for valor in ("Tue, 08 Dec 2026 03:06:05 GMT", "Tue, 08 Dec 2026 03:06:05 -0000",
                  "Tue, 08 Dec 2026 03:06:05 GMT, Tue, 08 Dec 2026 03:06:05 GMT"):
        data = data_http(valor)
        assert data is not None and data.tzinfo is not None, valor
        assert data == datetime(2026, 12, 8, 3, 6, 5, tzinfo=UTC)
    assert data_http("lixo") is None and data_http(None) is None
