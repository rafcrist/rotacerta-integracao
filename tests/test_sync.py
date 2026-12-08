"""Sincronização: carga, incremental, versões, fila, ausência e verificações.

Depois de cada falha simulada, o teste confere se os DADOS FINAIS estão corretos
(base_igual_ao_portal), não só se o programa "voltou a funcionar".
"""

import copy
from datetime import timedelta

import pytest

from app import repositorio as repo
from app.modelos import EntregaResumo
from app.portal import ErroTemporario
from app.sync import RespostaInvalida, Sincronizador
from tests.conftest import base_igual_ao_portal


def _fase(amb):
    return repo.estado(amb.conn)["fase"]


# ---------------- carga inicial ----------------
def test_carga_inicial_base_vazia(ambiente):
    amb = ambiente(quantidade=230)  # 5 páginas de 50
    amb.carga_completa()
    base_igual_ao_portal(amb)
    assert _fase(amb) == "incremental"
    assert amb.contar("SELECT count(*) FROM fila_historico") == 0
    assert amb.mundo.contagem_429 == 0  # bom cliente: nenhum 429 evitável


def test_carga_repetida_nao_duplica(ambiente):
    amb = ambiente(quantidade=120)
    amb.carga_completa()
    amb.sync.reconciliar()
    amb.esvaziar_fila()
    assert amb.contar("SELECT count(*) FROM entregas") == 120
    base_igual_ao_portal(amb)


def test_reinicio_no_meio_da_carga_retoma_sem_perder(ambiente, relogio):
    amb = ambiente(quantidade=230)
    amb.sync.passo_carga()
    amb.sync.passo_carga()
    # "mata" o processo: novo sincronizador e novo cliente, só o banco sobrevive
    novo = Sincronizador(amb.conn, amb.novo_cliente(), relogio, amb.cfg)
    novo.retomar()
    assert repo.estado(amb.conn)["carga_pagina"] == 2  # volta uma página por segurança
    amb.sync = novo
    amb.carga_completa()
    base_igual_ao_portal(amb)


def test_interrupcao_antes_do_commit_desfaz_a_pagina(ambiente, monkeypatch):
    amb = ambiente(quantidade=120)
    amb.sync.passo_carga()
    antes = amb.contar("SELECT count(*) FROM entregas")
    original = repo.atualizar_estado

    def quebra(*a, **k):
        raise RuntimeError("processo morreu antes do commit")

    monkeypatch.setattr(repo, "atualizar_estado", quebra)
    with pytest.raises(RuntimeError):
        amb.sync.passo_carga()
    monkeypatch.setattr(repo, "atualizar_estado", original)
    # a página 2 foi desfeita inteira: nem entregas, nem checkpoint
    assert amb.contar("SELECT count(*) FROM entregas") == antes
    assert repo.estado(amb.conn)["carga_pagina"] == 2
    amb.carga_completa()
    base_igual_ao_portal(amb)


def test_entrega_nova_durante_a_carga_e_capturada(ambiente, relogio):
    amb = ambiente(quantidade=120)
    amb.sync.passo_carga()
    for _ in range(7):  # surgem no topo e empurram as outras: só repetição, nada pulado
        relogio.avancar(1)
        amb.mundo.nova_entrega()
    amb.carga_completa()
    relogio.avancar(5)
    amb.sync.ciclo_incremental()
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


def test_pagina_vazia_inesperada_nao_avanca(ambiente):
    amb = ambiente(quantidade=120)
    amb.falha("vazio", rota="/v2/entregas")
    with pytest.raises(RespostaInvalida):
        amb.sync.passo_carga()
    assert repo.estado(amb.conn)["carga_pagina"] == 1
    amb.carga_completa()
    base_igual_ao_portal(amb)


def test_item_invalido_nao_derruba_a_pagina(ambiente):
    amb = ambiente(quantidade=60)
    amb.carga_completa()
    alvo = amb.mundo.avancar()
    amb.falha("item_invalido", rota="/v2/entregas")
    amb.sync.ciclo_incremental()  # o primeiro item (o alterado) vem corrompido
    amb.esvaziar_fila()           # mas o detalhe dele é buscado e corrige
    base_igual_ao_portal(amb)
    assert alvo


# ---------------- incremental e marca d'água ----------------
def test_incremental_pega_novas_e_alteradas(ambiente, relogio):
    amb = ambiente(quantidade=80)
    amb.carga_completa()
    for _ in range(5):
        relogio.avancar(10)
        amb.mundo.avancar()
        amb.mundo.nova_entrega()
    relogio.avancar(30)
    amb.sync.ciclo_incremental()
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


def test_marca_dagua_nao_avanca_se_uma_pagina_falhar(ambiente, relogio):
    amb = ambiente(quantidade=60)
    amb.carga_completa()
    marca = repo.estado(amb.conn)["marca_dagua"]
    for codigo in list(amb.mundo.entregas):  # 60 entregas DISTINTAS -> 2 páginas no incremental
        relogio.avancar(1)
        amb.mundo.avancar(codigo, status="ocorrencia")
    # página 1 ok, página 2 falha em todas as tentativas
    original = amb.portal.listar

    def listar_falhando(**params):
        if params.get("pagina") == 2:
            raise ErroTemporario("simulado: página 2 indisponível")
        return original(**params)

    amb.portal.listar = listar_falhando
    with pytest.raises(ErroTemporario):
        amb.sync.ciclo_incremental()
    assert repo.estado(amb.conn)["marca_dagua"] == marca  # não avançou
    amb.portal.listar = original
    amb.sync.ciclo_incremental()
    amb.esvaziar_fila()
    assert repo.estado(amb.conn)["marca_dagua"] > marca
    base_igual_ao_portal(amb)


def test_horario_no_futuro_nao_empurra_a_marca(ambiente, relogio):
    amb = ambiente(quantidade=20)
    amb.carga_completa()
    entrega = next(iter(amb.mundo.entregas.values()))
    futuro = relogio.agora() + timedelta(days=30)
    entrega["atualizado_em"] = futuro.isoformat()
    amb.sync.ciclo_incremental()
    assert repo.estado(amb.conn)["marca_dagua"] < relogio.agora() + timedelta(minutes=6)


def test_incremental_usa_sobreposicao(ambiente, relogio):
    amb = ambiente(quantidade=10)
    amb.carga_completa()
    amb.sync.ciclo_incremental()
    marca = repo.estado(amb.conn)["marca_dagua"]
    # alteração gravada pelo portal com horário 1 min ANTES da marca (atraso do lado de lá)
    entrega = amb.mundo.avancar()
    entrega["atualizado_em"] = (marca - timedelta(seconds=60)).isoformat()
    amb.mundo.entregas[entrega["codigo_rastreio"]] = entrega
    amb.sync.ciclo_incremental()
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


# ---------------- regras de versão ----------------
def _resumo(amb, codigo):
    bruto = amb.mundo.resumo(amb.mundo.entregas[codigo])
    return EntregaResumo.model_validate(bruto), bruto


def test_resposta_antiga_nao_regride(ambiente, relogio):
    amb = ambiente(quantidade=5)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    velho, bruto_velho = _resumo(amb, codigo)
    velho_bruto = copy.deepcopy(bruto_velho)
    relogio.avancar(60)
    amb.mundo.avancar(codigo)
    amb.sync.ciclo_incremental()
    amb.esvaziar_fila()
    with amb.conn.transaction():
        resultado = repo.gravar_entrega(amb.conn, EntregaResumo.model_validate(velho_bruto),
                                        velho_bruto, relogio.agora(), "lista")
    assert resultado is repo.Resultado.ANTIGA
    base_igual_ao_portal(amb)  # nada regrediu


def test_mesmo_horario_conteudo_diferente_vira_conflito_e_vai_para_fila(ambiente, relogio):
    amb = ambiente(quantidade=5)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    _, bruto = _resumo(amb, codigo)
    bruto = copy.deepcopy(bruto)
    bruto["volumes"] = (bruto["volumes"] or 0) + 1  # mesmo atualizado_em, conteúdo diferente
    with amb.conn.transaction():
        resultado = repo.gravar_entrega(amb.conn, EntregaResumo.model_validate(bruto), bruto,
                                        relogio.agora(), "lista", repo.PRIORIDADE_RECENTE)
    assert resultado is repo.Resultado.CONFLITO
    assert amb.contar("SELECT prioridade FROM fila_historico WHERE codigo_rastreio=%s", codigo) == 0
    amb.esvaziar_fila()  # o detalhe confirma a versão do portal
    base_igual_ao_portal(amb)


def test_detalhe_antigo_nao_substitui_historico(ambiente, relogio):
    amb = ambiente(quantidade=5)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    relogio.avancar(60)
    amb.mundo.avancar(codigo)
    amb.sync.ciclo_incremental()          # lista já mostrou a versão nova
    amb.falha("detalhe_antigo", rota=f"/v2/entregas/{codigo}")
    amb.sync.processar_fila(10)           # mas o detalhe veio velho
    tarefa = amb.conn.execute(
        "SELECT tentativas, ultimo_erro FROM fila_historico WHERE codigo_rastreio=%s",
        (codigo,)).fetchone()
    assert tarefa == (1, "detalhe_desatualizado")  # continua pendente, com backoff
    relogio.avancar(120)
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


def test_lista_nao_apaga_campos_que_so_existem_no_detalhe(ambiente, relogio):
    amb = ambiente(quantidade=3)
    codigo = next(iter(amb.mundo.entregas))
    amb.mundo.entregas[codigo]["so_no_detalhe"] = "x"  # aparece no detalhe e na lista do falso…
    amb.carga_completa()
    _, bruto = _resumo(amb, codigo)
    bruto = {k: v for k, v in bruto.items() if k != "so_no_detalhe"}  # …lista sem o campo
    relogio.avancar(5)
    bruto["atualizado_em"] = relogio.agora().isoformat()
    with amb.conn.transaction():
        repo.gravar_entrega(amb.conn, EntregaResumo.model_validate(bruto), bruto,
                            relogio.agora(), "lista")
    guardado = amb.conn.execute("SELECT dados_brutos FROM entregas WHERE codigo_rastreio=%s",
                                (codigo,)).fetchone()[0]
    assert guardado["so_no_detalhe"] == "x"


def test_campo_novo_e_status_desconhecido_sao_preservados(ambiente):
    amb = ambiente(quantidade=3)
    codigo = next(iter(amb.mundo.entregas))
    amb.mundo.entregas[codigo]["campo_do_futuro"] = {"a": 1}
    amb.mundo.entregas[codigo]["status"] = "em_quarentena"
    amb.carga_completa()
    status, bruto = amb.conn.execute(
        "SELECT status, dados_brutos FROM entregas WHERE codigo_rastreio=%s", (codigo,)).fetchone()
    assert status == "em_quarentena"
    assert bruto["campo_do_futuro"] == {"a": 1}


# ---------------- histórico ----------------
def test_historico_vazio_e_legitimo(ambiente):
    amb = ambiente(quantidade=3)
    codigo = next(iter(amb.mundo.entregas))
    amb.mundo.entregas[codigo]["ocorrencias"] = []
    amb.carga_completa()
    assert amb.contar("SELECT count(*) FROM ocorrencias WHERE codigo_rastreio=%s", codigo) == 0
    assert amb.contar("SELECT count(*) FROM entregas WHERE codigo_rastreio=%s "
                      "AND historico_versao IS NOT NULL", codigo) == 1


def test_historico_ausente_nao_apaga_o_gravado(ambiente, relogio):
    amb = ambiente(quantidade=3)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    antes = amb.contar("SELECT count(*) FROM ocorrencias WHERE codigo_rastreio=%s", codigo)
    relogio.avancar(60)
    amb.mundo.avancar(codigo)
    amb.sync.ciclo_incremental()
    amb.falha("sem_ocorrencias", rota=f"/v2/entregas/{codigo}")
    amb.sync.processar_fila(10)
    assert amb.contar("SELECT count(*) FROM ocorrencias WHERE codigo_rastreio=%s", codigo) == antes
    relogio.avancar(120)
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


def test_detalhe_de_outro_codigo_e_rejeitado(ambiente, relogio):
    amb = ambiente(quantidade=3)
    codigo = next(iter(amb.mundo.entregas))
    amb.falha("codigo_errado", rota=f"/v2/entregas/{codigo}")
    amb.carga_completa()  # 1ª tentativa rejeitada; tarefa reagendada
    assert amb.contar("SELECT count(*) FROM fila_historico WHERE codigo_rastreio=%s", codigo) == 1
    relogio.avancar(60)
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


def test_ocorrencia_corrigida_sem_mudar_horario_e_achada_pela_auditoria(ambiente):
    amb = ambiente(quantidade=3)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    amb.mundo.corrigir_ocorrencia_sem_atualizar(codigo)
    for _ in range(3):  # a auditoria passa por todas
        amb.sync.auditar_um()
    base_igual_ao_portal(amb)


def test_historico_substituido_de_forma_atomica(ambiente, relogio, monkeypatch):
    amb = ambiente(quantidade=3)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    antes = amb.conn.execute("SELECT tipo FROM ocorrencias WHERE codigo_rastreio=%s ORDER BY seq",
                             (codigo,)).fetchall()
    relogio.avancar(60)
    amb.mundo.avancar(codigo)
    amb.sync.ciclo_incremental()
    import app.repositorio as modulo

    original = modulo.hash_historico

    def quebra_no_meio(*a, **k):
        raise RuntimeError("queda no meio da troca do histórico")

    monkeypatch.setattr(modulo, "hash_historico", quebra_no_meio)
    with pytest.raises(RuntimeError):
        amb.sync.processar_fila(10)
    monkeypatch.setattr(modulo, "hash_historico", original)
    depois = amb.conn.execute("SELECT tipo FROM ocorrencias WHERE codigo_rastreio=%s ORDER BY seq",
                              (codigo,)).fetchall()
    assert depois == antes  # nada pela metade
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


# ---------------- fila ----------------
def test_fila_sem_starvation(ambiente, relogio):
    amb = ambiente(quantidade=40)
    amb.carga_completa()
    agora = relogio.agora()
    codigos = list(amb.mundo.entregas)
    with amb.conn.transaction():
        for c in codigos[:20]:  # 20 tarefas antigas, prioridade normal
            repo.enfileirar(amb.conn, c, agora, agora - timedelta(hours=1), repo.PRIORIDADE_NORMAL)
        for c in codigos[20:]:  # 20 tarefas recentes, prioridade alta
            repo.enfileirar(amb.conn, c, agora, agora, repo.PRIORIDADE_RECENTE)
    lote = repo.proximas_tarefas(amb.conn, 10, agora)
    escolhidos = {t.codigo for t in lote}
    assert len(escolhidos & set(codigos[20:])) == 5  # metade para as recentes
    assert len(escolhidos & set(codigos[:20])) == 5  # metade para as mais antigas


def test_entrega_problematica_nao_trava_as_outras(ambiente, relogio):
    amb = ambiente(quantidade=30)
    ruim = next(iter(amb.mundo.entregas))
    amb.falha("codigo_errado", rota=f"/v2/entregas/{ruim}", vezes=1000)
    amb.carga_completa()
    assert amb.contar("SELECT count(*) FROM fila_historico") == 1
    tentativas, proxima = amb.conn.execute(
        "SELECT tentativas, proxima_tentativa_em FROM fila_historico").fetchone()
    assert tentativas >= 1 and proxima > relogio.agora()
    assert amb.contar("SELECT count(*) FROM entregas WHERE historico_versao IS NOT NULL") == 29


def test_fila_sobrevive_a_reinicio(ambiente, relogio):
    amb = ambiente(quantidade=60)
    amb.sync.passo_carga()  # 50 entregas na fila, nenhuma processada ainda
    pendentes = amb.contar("SELECT count(*) FROM fila_historico")
    assert pendentes > 0
    amb.sync = Sincronizador(amb.conn, amb.novo_cliente(), relogio, amb.cfg)
    amb.carga_completa()
    base_igual_ao_portal(amb)


# ---------------- ausência e reconciliação ----------------
def test_entrega_removida_vira_suspeita_depois_ausente_sem_apagar(ambiente):
    amb = ambiente(quantidade=60)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    amb.mundo.entregas.pop(codigo)
    amb.sync.reconciliar()
    assert amb.contar("SELECT count(*) FROM entregas WHERE codigo_rastreio=%s "
                      "AND suspeita_ausencia_em IS NOT NULL AND ausente_desde IS NULL", codigo) == 1
    amb.esvaziar_fila()  # detalhe responde 404 -> ausência confirmada
    assert amb.contar("SELECT count(*) FROM entregas WHERE codigo_rastreio=%s "
                      "AND ausente_desde IS NOT NULL", codigo) == 1
    assert amb.contar("SELECT count(*) FROM entregas") == 60  # nada apagado
    base_igual_ao_portal(amb)


def test_ausente_que_reaparece_volta_a_ser_presente(ambiente):
    amb = ambiente(quantidade=10)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    guardada = amb.mundo.entregas.pop(codigo)
    amb.sync.reconciliar()
    amb.esvaziar_fila()
    amb.mundo.entregas[codigo] = guardada
    amb.sync.reconciliar()
    assert amb.contar("SELECT count(*) FROM entregas WHERE codigo_rastreio=%s "
                      "AND ausente_desde IS NULL AND suspeita_ausencia_em IS NULL", codigo) == 1


def test_reconciliacao_incompleta_nao_marca_ausencia(ambiente):
    amb = ambiente(quantidade=120)
    amb.carga_completa()
    original = amb.portal.listar

    def falha_na_pagina_2(**params):
        if params.get("pagina") == 2:
            raise ErroTemporario("simulado")
        return original(**params)

    amb.portal.listar = falha_na_pagina_2
    with pytest.raises(ErroTemporario):
        amb.sync.reconciliar()
    assert amb.contar("SELECT count(*) FROM entregas WHERE suspeita_ausencia_em IS NOT NULL") == 0
    completa = amb.conn.execute(
        "SELECT completa FROM verificacoes WHERE tipo='identidade' ORDER BY id DESC").fetchone()[0]
    assert completa is False


def test_contagens_iguais_com_codigos_diferentes_sao_detectadas(ambiente):
    amb = ambiente(quantidade=30)
    amb.carga_completa()
    # troca uma entrega por outra no portal, sem a base acompanhar: contagens continuam iguais
    removida = next(iter(amb.mundo.entregas))
    entrega_removida = amb.mundo.entregas.pop(removida)
    nova = amb.mundo.nova_entrega()
    nova["status"] = entrega_removida["status"]
    assert amb.sync.verificar_contagem() is True  # nível 1 NÃO enxerga a diferença…
    resultado = amb.sync.reconciliar()            # …nível 2 enxerga
    assert resultado["identidade"]["faltavam_na_base"] == 1
    assert resultado["identidade"]["nao_vistos_no_portal"] == 1
    amb.esvaziar_fila()
    base_igual_ao_portal(amb)


def test_conteudo_divergente_com_contagens_iguais_e_corrigido(ambiente):
    amb = ambiente(quantidade=20)
    amb.carga_completa()
    codigo = next(iter(amb.mundo.entregas))
    amb.conn.execute("UPDATE entregas SET valor_frete = 0, versao_hash = 'adulterado' "
                     "WHERE codigo_rastreio=%s", (codigo,))
    resultado = amb.sync.reconciliar()
    assert resultado["conteudo"]["corrigidos"] == 1
    assert amb.contar("SELECT count(*) FROM entregas WHERE codigo_rastreio=%s AND valor_frete > 0",
                      codigo) == 1


def test_verificacao_de_contagem_detecta_divergencia(ambiente):
    amb = ambiente(quantidade=20)
    amb.carga_completa()
    amb.mundo.nova_entrega()
    assert amb.sync.verificar_contagem() is False
    assert repo.estado(amb.conn)["divergencias_seguidas"] == 1


# ---------------- conta ----------------
def test_conta_encerrada_e_nao_liberada(ambiente):
    amb = ambiente(quantidade=1)
    assert amb.sync.verificar_conta() == "ok"
    amb.mundo.liberado = False
    assert amb.sync.verificar_conta() == "conta_nao_liberada"
    amb.mundo.encerrado = True
    assert amb.sync.verificar_conta() == "acesso_encerrado"
