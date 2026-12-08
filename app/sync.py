"""Algoritmos de sincronização: carga inicial, incremental, fila de históricos,
verificação de contagem, reconciliação (identidade + conteúdo) e auditoria rotativa.

Cada operação faz as requisições FORA de transação e grava DENTRO de uma transação curta.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import psycopg

from app import repositorio as repo
from app.config import Config
from app.modelos import EntregaDetalhe, EntregaResumo, PaginaEntregas, ValidationError
from app.portal import (
    ErroCircuitoAberto,
    ErroNaoEncontrado,
    ErroPermanente,
    ErroTemporario,
    Interrompido,
    PortalClient,
    Resposta,
)
from app.relogio import Relogio

log = logging.getLogger("coletor")

BRT = timezone(timedelta(hours=-3))
POR_PAGINA = 50
LIMITE_PAGINAS = 2000            # trava de segurança contra laço infinito de paginação
FUTURO_TOLERADO = timedelta(minutes=5)
TENTATIVAS_PAGINA_RECONCILIACAO = 3  # cada uma já tem as tentativas do cliente HTTP
# Um total que despenca de uma vez (ex.: uma resposta com total 0) é tratado como resposta
# inválida na reconciliação: sem isso, um único soluço viraria milhares de "suspeitas".
FRACAO_MINIMA_DO_TOTAL = 0.5
MINIMO_PARA_COMPARAR_TOTAL = 20
STATUS_CONHECIDOS = ["aguardando_coleta", "coletada", "em_transferencia", "em_rota_entrega",
                     "entregue", "ocorrencia", "devolvida", "cancelada"]


class RespostaInvalida(ErroTemporario):
    """HTTP 200, mas o conteúdo não respeita o contrato. Não gravar; tentar de novo depois."""


def _data_portal(resposta: Resposta, relogio: Relogio) -> datetime:
    return resposta.data_portal or relogio.agora()


class Sincronizador:
    def __init__(self, conn: psycopg.Connection, portal: PortalClient, relogio: Relogio,
                 cfg: Config, parar: Callable[[], bool] = lambda: False) -> None:
        self.conn = conn
        self.portal = portal
        self.relogio = relogio
        self.cfg = cfg
        self.parar = parar
        self.auditorias = 0
        self.auditorias_divergentes = 0
        self.auditoria_iniciada_em: datetime | None = None

    # ---------- utilidades ----------
    def evento(self, nivel: str, tipo: str, mensagem: str) -> None:
        getattr(log, {"erro": "error", "aviso": "warning"}.get(nivel, "info"))("%s: %s", tipo, mensagem)
        try:
            repo.registrar_evento(self.conn, self.relogio.agora(), nivel, tipo, mensagem)
        except psycopg.Error:
            log.exception("não foi possível gravar o evento")

    def salvar_metricas(self, situacao_coletor: str | None = None) -> None:
        m = self.portal.metricas
        campos: dict[str, Any] = dict(
            heartbeat_em=self.relogio.agora(), situacao_portal=m.situacao, circuito=m.circuito,
            falhas_seguidas=m.falhas_seguidas, requisicoes_total=m.requisicoes,
            respostas_429_total=m.respostas_429, latencia_media_ms=m.latencia_media_ms,
            ratelimit_limite=m.ratelimit_limite, ratelimit_restante=m.ratelimit_restante,
            ultima_resposta_ok_em=m.ultima_resposta_ok_em)
        if situacao_coletor:
            campos["situacao_coletor"] = situacao_coletor
        repo.atualizar_estado(self.conn, **campos)

    def _validar_pagina(self, resposta: Resposta, pagina: int) -> PaginaEntregas:
        try:
            pag = PaginaEntregas.model_validate(resposta.dados)
        except ValidationError as erro:
            raise RespostaInvalida(f"página {pagina} fora do contrato: {erro.error_count()} erro(s)") \
                from None
        if not pag.itens and pag.total > 0 and pagina <= pag.total_paginas:
            raise RespostaInvalida(f"página {pagina} veio vazia, mas o total é {pag.total}")
        return pag

    def _gravar_itens(self, itens: list[dict], agora: datetime, prioridade: int,
                      contagem: dict[str, int] | None = None) -> tuple[list[EntregaResumo], int]:
        """Grava os itens válidos de uma página (chamar dentro de transação).

        Um item inválido não derruba a página: os válidos são seguros de gravar (versionados),
        e o inválido, se já conhecido, vai para a fila para o detalhe tentar de novo.
        """
        validos: list[EntregaResumo] = []
        invalidos = 0
        for bruto in itens:
            try:
                entrega = EntregaResumo.model_validate(bruto)
                # Savepoint por item: se o banco recusar ESTE item (valor fora da precisão da
                # coluna, caractere NUL...), só ele é desfeito; a página e o checkpoint seguem.
                with self.conn.transaction():
                    resultado = repo.gravar_entrega(self.conn, entrega, bruto, agora, "lista",
                                                    prioridade)
            except (ValidationError, psycopg.DataError):
                invalidos += 1
                codigo = bruto.get("codigo_rastreio") if isinstance(bruto, dict) else None
                existe = isinstance(codigo, str) and self.conn.execute(
                    "SELECT atualizado_em_portal FROM entregas WHERE codigo_rastreio=%s",
                    (codigo,)).fetchone()
                if existe:
                    repo.enfileirar(self.conn, codigo, existe[0], agora, prioridade)
                continue
            if contagem is not None:
                contagem[resultado.value] = contagem.get(resultado.value, 0) + 1
            if resultado is repo.Resultado.CONFLITO:
                repo.registrar_evento(self.conn, agora, "aviso", "conflito_mesma_versao",
                                      f"{entrega.codigo_rastreio}: mesmo atualizado_em com conteúdo "
                                      "diferente; aceita a leitura mais recente e o detalhe confirma")
            if resultado is repo.Resultado.ANTIGA:
                repo.registrar_evento(self.conn, agora, "aviso", "resposta_antiga",
                                      f"{entrega.codigo_rastreio}: lista trouxe versão mais antiga "
                                      "que a gravada; mantida a mais nova")
            validos.append(entrega)
        if invalidos:
            repo.registrar_evento(self.conn, agora, "aviso", "item_invalido",
                                  f"{invalidos} item(ns) fora do contrato ou recusado(s) pelo banco "
                                  "ignorado(s) nesta página (a reconciliação os traz depois)")
        return validos, invalidos

    # ---------- carga inicial ----------
    def retomar(self) -> None:
        """Ao reiniciar no meio da carga, volta uma página (sobreposição de segurança)."""
        st = repo.estado(self.conn)
        if st["fase"] == "carga_inicial" and st["carga_pagina"] > 1:
            repo.atualizar_estado(self.conn, carga_pagina=st["carga_pagina"] - 1)
            self.evento("info", "retomada", f"retomando a carga inicial na página "
                                            f"{st['carga_pagina'] - 1}")

    def passo_carga(self) -> bool:
        """Processa UMA página da carga inicial. Devolve True quando a carga terminou."""
        st = repo.estado(self.conn)
        pagina = st["carga_pagina"]
        resposta = self.portal.listar(ordenar="-criado_em", por_pagina=POR_PAGINA, pagina=pagina)
        pag = self._validar_pagina(resposta, pagina)
        agora = self.relogio.agora()
        with self.conn.transaction():
            iniciada = st["carga_iniciada_em"] or _data_portal(resposta, self.relogio)
            self._gravar_itens(pag.itens, agora, repo.PRIORIDADE_NORMAL)
            repo.atualizar_estado(self.conn, carga_pagina=pagina + 1,
                                  carga_total_paginas=pag.total_paginas, carga_iniciada_em=iniciada)
        log.info("carga inicial: página %d/%d (%d itens)", pagina, pag.total_paginas, len(pag.itens))
        if pagina >= pag.total_paginas:
            with self.conn.transaction():
                # A marca d'água começa no INÍCIO da carga: o que mudou durante ela será pego
                # pelo primeiro incremental (a sobreposição cobre pequenas diferenças).
                repo.atualizar_estado(self.conn, fase="incremental", marca_dagua=iniciada)
            self.evento("info", "carga_concluida",
                        f"lista completa ({pag.total} entregas); seguindo com históricos e incremental")
            return True
        return False

    # ---------- incremental ----------
    def ciclo_incremental(self) -> int:
        st = repo.estado(self.conn)
        marca: datetime = st["marca_dagua"]
        desde = marca - timedelta(seconds=self.cfg.sobreposicao_s)
        maior = marca
        pagina, total_itens = 1, 0
        while pagina <= LIMITE_PAGINAS:
            if self.parar():  # a marca d'água não avança: o próximo ciclo refaz tudo
                raise Interrompido("parada pedida no meio do incremental")
            # -atualizado_em: uma entrega alterada durante a paginação vai para o topo (já lido)
            # e só gera repetição; na ordem crescente ela poderia "empurrar" outra para fora.
            resposta = self.portal.listar(
                atualizado_desde=desde.astimezone(BRT).isoformat(timespec="seconds"),
                ordenar="-atualizado_em", por_pagina=POR_PAGINA, pagina=pagina)
            pag = self._validar_pagina(resposta, pagina)
            limite_futuro = _data_portal(resposta, self.relogio) + FUTURO_TOLERADO
            agora = self.relogio.agora()
            with self.conn.transaction():
                validos, _ = self._gravar_itens(pag.itens, agora, repo.PRIORIDADE_RECENTE)
            for entrega in validos:
                if entrega.atualizado_em > limite_futuro:
                    self.evento("aviso", "horario_anomalo",
                                f"{entrega.codigo_rastreio}: atualizado_em no futuro "
                                f"({entrega.atualizado_em.isoformat()}); não move a marca d'água")
                else:
                    maior = max(maior, entrega.atualizado_em)
            total_itens += len(pag.itens)
            if pagina >= pag.total_paginas:
                break
            pagina += 1
        # Só chega aqui se TODAS as páginas deram certo. A marca nunca recua.
        with self.conn.transaction():
            repo.atualizar_estado(self.conn, marca_dagua=max(marca, maior),
                                  ultimo_incremental_ok_em=self.relogio.agora())
        if total_itens:
            log.info("incremental: %d alteração(ões) desde %s", total_itens,
                     desde.astimezone(BRT).strftime("%H:%M:%S"))
        return total_itens

    # ---------- fila de históricos ----------
    def processar_fila(self, limite: int) -> int:
        tarefas = repo.proximas_tarefas(self.conn, limite, self.relogio.agora())
        feitas = 0
        for tarefa in tarefas:
            if self.parar():
                break
            # Um ErroTemporario sobe e interrompe o lote (o laço espera e tenta de novo), mas
            # antes a tarefa é adiada (ver _buscar_detalhe): ela não volta à frente da fila.
            self._buscar_detalhe(tarefa.codigo)
            feitas += 1
        return feitas

    def _buscar_detalhe(self, codigo: str) -> bool | None:
        """Busca e grava um detalhe. Devolve se o histórico mudou (None = não aplicado)."""
        try:
            resposta = self.portal.detalhe(codigo)
        except ErroCircuitoAberto:
            raise  # o portal está fora: nada a ver com esta entrega
        except ErroTemporario as erro:
            # Pode ser só esta entrega (500 ou 404 estranho só no detalhe dela). Adiar com
            # backoff próprio evita que ela fique sempre na frente e trave a fila inteira.
            with self.conn.transaction():
                self._adiar(codigo, str(erro), self.relogio.agora())
            raise
        except ErroNaoEncontrado as erro:
            suspeita = self.conn.execute(
                "SELECT suspeita_ausencia_em FROM entregas WHERE codigo_rastreio=%s",
                (codigo,)).fetchone()
            if suspeita is not None and suspeita[0] is not None:
                # Dois passos: não apareceu numa reconciliação completa E o detalhe diz 404.
                repo.confirmar_ausencia(self.conn, codigo, self.relogio.agora())
                self.evento("aviso", "ausencia_confirmada",
                            f"{codigo}: o portal respondeu 404; marcada como ausente (não apagada)")
            else:
                # Sem a suspeita da reconciliação, um 404 isolado pode ser momentâneo.
                with self.conn.transaction():
                    self._adiar(codigo, f"404 sem suspeita prévia ({erro.codigo})",
                                self.relogio.agora())
                self.evento("aviso", "detalhe_404_sem_suspeita",
                            f"{codigo}: detalhe respondeu 404, mas a entrega não era suspeita; "
                            "nova tentativa depois (ausência só após reconciliação completa)")
            return None
        except ErroPermanente as erro:
            with self.conn.transaction():
                self._adiar(codigo, str(erro), self.relogio.agora())
            self.evento("aviso", "detalhe_recusado", f"{codigo}: {erro}")
            return None
        agora = self.relogio.agora()
        try:
            detalhe = EntregaDetalhe.model_validate(resposta.dados)
            if detalhe.codigo_rastreio != codigo:
                raise ValueError(f"pedi {codigo} e veio {detalhe.codigo_rastreio}")
        except (ValidationError, ValueError) as erro:
            motivo = (f"{erro.error_count()} campo(s) fora do contrato"
                      if isinstance(erro, ValidationError) else str(erro))
            with self.conn.transaction():
                self._adiar(codigo, f"detalhe_invalido: {motivo}", agora)
            self.evento("aviso", "detalhe_invalido", f"{codigo}: {motivo}; histórico preservado")
            return None
        try:
            resultado, mudou = repo.gravar_detalhe(self.conn, detalhe, resposta.dados, agora)
        except psycopg.DataError as erro:
            # Passou no contrato, mas o banco recusou (valor fora da precisão, caractere NUL...).
            # A transação do detalhe foi desfeita inteira; a tarefa é adiada, as outras seguem.
            motivo = f"recusado pelo banco: {type(erro).__name__}"
            with self.conn.transaction():
                self._adiar(codigo, motivo, agora)
            self.evento("aviso", "detalhe_recusado_pelo_banco", f"{codigo}: {motivo}")
            return None
        if resultado is repo.Resultado.ANTIGA:
            self.evento("aviso", "detalhe_desatualizado",
                        f"{codigo}: detalhe mais antigo que a versão conhecida; "
                        "histórico mantido, nova tentativa agendada")
            return None
        return mudou

    def _adiar(self, codigo: str, erro: str, agora: datetime) -> None:
        """Falha específica de uma entrega: reagenda a tarefa (sem travar as outras).
        Se a busca veio da auditoria (sem tarefa na fila), marca como auditada para a
        auditoria rotativa seguir para a próxima entrega em vez de insistir nesta."""
        repo.adiar_tarefa(self.conn, codigo, erro, agora)
        if not self.conn.execute("SELECT 1 FROM fila_historico WHERE codigo_rastreio=%s",
                                 (codigo,)).fetchone():
            repo.marcar_auditada(self.conn, codigo, agora)

    # ---------- conta ----------
    def verificar_conta(self) -> str:
        dados = self.portal.conta_estado().dados
        if not isinstance(dados, dict):
            raise RespostaInvalida("conta/estado fora do contrato")
        if dados.get("encerrado"):
            return "acesso_encerrado"
        if dados.get("liberado") is False:
            return "conta_nao_liberada"
        return "ok"

    # ---------- verificação nível 1: contagem ----------
    def verificar_contagem(self) -> bool:
        iniciada = self.relogio.agora()
        total_portal = self._total_portal()
        locais = repo.contagem_local_por_status(self.conn)
        status = sorted(set(STATUS_CONHECIDOS) | set(locais))
        portal_por_status = {s: self._total_portal(status=s) for s in status}
        total_local = sum(locais.values())
        divergencias = {s: {"base": locais.get(s, 0), "portal": n}
                        for s, n in portal_por_status.items() if locais.get(s, 0) != n}
        if total_local != total_portal:
            divergencias["_total"] = {"base": total_local, "portal": total_portal}
        resumo = repo.resumo_local(self.conn, self.relogio.agora())
        ok = not divergencias
        with self.conn.transaction():
            repo.registrar_verificacao(
                self.conn, "contagem", iniciada, self.relogio.agora(), True,
                f"total e {len(status)} status (consultas sequenciais, não simultâneas)",
                {"ok": ok, "total_portal": total_portal, "total_base": total_local,
                 "divergencias": divergencias,
                 "historicos_pendentes": resumo["historicos_pendentes"],
                 "suspeitas": resumo["suspeitas"], "ausentes": resumo["ausentes"],
                 "tarefas_com_erro": resumo["tarefas_com_erro"]})
            seguidas = 0 if ok else repo.estado(self.conn)["divergencias_seguidas"] + 1
            repo.atualizar_estado(self.conn, divergencias_seguidas=seguidas)
        if not ok:
            self.evento("aviso", "divergencia_contagem", f"contagens diferentes: {divergencias}")
        return ok

    def _total_portal(self, **filtro: str) -> int:
        resposta = self.portal.listar(por_pagina=1, pagina=1, **filtro)
        try:
            return PaginaEntregas.model_validate(resposta.dados).total
        except ValidationError:
            raise RespostaInvalida("contagem fora do contrato") from None

    # ---------- verificação níveis 2 e 3: reconciliação ----------
    def reconciliar(self) -> dict[str, Any]:
        iniciada = self.relogio.agora()
        vistos: set[str] = set()
        repetidos = 0
        contagem: dict[str, int] = {}
        pagina = 1
        presentes = self.conn.execute(
            "SELECT count(*) FROM entregas WHERE ausente_desde IS NULL").fetchone()[0]
        self.evento("info", "reconciliacao_inicio", "conferindo identidade e conteúdo com o portal")
        try:
            while pagina <= LIMITE_PAGINAS:
                if self.parar():  # incompleta: registrada como tal e sem marcar ausências
                    raise Interrompido("parada pedida no meio da reconciliação")
                pag = self._pagina_da_reconciliacao(pagina, presentes)
                with self.conn.transaction():
                    validos, _ = self._gravar_itens(pag.itens, self.relogio.agora(),
                                                    repo.PRIORIDADE_NORMAL, contagem)
                for entrega in validos:
                    if entrega.codigo_rastreio in vistos:
                        repetidos += 1
                    vistos.add(entrega.codigo_rastreio)
                if pagina >= pag.total_paginas:
                    break
                pagina += 1
        except (ErroTemporario, Interrompido) as erro:
            # Reconciliação INCOMPLETA: registra, mas nunca marca ausências.
            with self.conn.transaction():
                repo.registrar_verificacao(
                    self.conn, "identidade", iniciada, self.relogio.agora(), False,
                    f"interrompida na página {pagina}", {"erro": str(erro)})
            raise
        agora = self.relogio.agora()
        with self.conn.transaction():
            suspeitos = repo.marcar_suspeitas(self.conn, vistos, agora)
            identidade = {
                "codigos_no_portal": len(vistos),
                "faltavam_na_base": contagem.get("inserida", 0),
                "nao_vistos_no_portal": len(suspeitos),
                "repetidos_na_paginacao": repetidos,
                "ok": contagem.get("inserida", 0) == 0 and not suspeitos,
            }
            conteudo = {
                "comparados": sum(contagem.values()),
                "iguais": contagem.get("igual", 0),
                "corrigidos": contagem.get("atualizada", 0) + contagem.get("conflito_mesma_versao", 0),
                "conflitos_mesma_versao": contagem.get("conflito_mesma_versao", 0),
                "respostas_antigas": contagem.get("resposta_antiga", 0),
            }
            conteudo["ok"] = conteudo["corrigidos"] == 0
            escopo = f"passe completo pela lista ({pagina} páginas)"
            repo.registrar_verificacao(self.conn, "identidade", iniciada, agora, True, escopo,
                                       identidade)
            repo.registrar_verificacao(self.conn, "conteudo", iniciada, agora, True,
                                       "campos principais de todas as entregas listadas", conteudo)
            repo.atualizar_estado(self.conn, ultima_reconciliacao_ok_em=agora,
                                  divergencias_seguidas=0)
        self.evento("info", "reconciliacao_fim",
                    f"{len(vistos)} códigos conferidos; {identidade['faltavam_na_base']} faltavam "
                    f"na base; {len(suspeitos)} não vistos no portal (suspeitos); "
                    f"{conteudo['corrigidos']} com conteúdo corrigido")
        return {"identidade": identidade, "conteudo": conteudo}

    def _pagina_da_reconciliacao(self, pagina: int, presentes: int) -> PaginaEntregas:
        """Uma página do passe completo, com insistência. O passe tem ~62 páginas e o portal
        falha de propósito: perder o passe inteiro por causa de uma página desperdiçaria todo o
        orçamento já gasto nele."""
        for tentativa in range(1, TENTATIVAS_PAGINA_RECONCILIACAO + 1):
            try:
                resposta = self.portal.listar(ordenar="-criado_em", por_pagina=POR_PAGINA,
                                              pagina=pagina)
                pag = self._validar_pagina(resposta, pagina)
                if (presentes >= MINIMO_PARA_COMPARAR_TOTAL
                        and pag.total < presentes * FRACAO_MINIMA_DO_TOTAL):
                    raise RespostaInvalida(f"total do portal caiu de forma suspeita: {pag.total} "
                                           f"(a base tem {presentes} presentes)")
                return pag
            except ErroCircuitoAberto:
                raise  # portal fora: o circuit breaker decide quando voltar
            except ErroTemporario as erro:
                if tentativa == TENTATIVAS_PAGINA_RECONCILIACAO:
                    raise
                self.evento("aviso", "pagina_repetida",
                            f"reconciliação, página {pagina}: {erro}; tentando de novo")
        raise AssertionError("inalcançável")

    # ---------- auditoria rotativa de históricos ----------
    def auditar_um(self) -> bool:
        codigo = repo.entrega_para_auditar(self.conn)
        if codigo is None:
            return False
        if self.auditoria_iniciada_em is None:
            self.auditoria_iniciada_em = self.relogio.agora()
        mudou = self._buscar_detalhe(codigo)
        self.auditorias += 1
        if mudou:
            self.auditorias_divergentes += 1
            self.evento("aviso", "historico_divergente",
                        f"{codigo}: histórico diferente do portal (sem mudança de atualizado_em); "
                        "corrigido")
        if self.auditorias >= 20:
            with self.conn.transaction():
                repo.registrar_verificacao(
                    self.conn, "auditoria_historico", self.auditoria_iniciada_em,
                    self.relogio.agora(), True, f"amostra rotativa de {self.auditorias} históricos",
                    {"auditados": self.auditorias, "divergentes": self.auditorias_divergentes,
                     "ok": self.auditorias_divergentes == 0})
            self.auditorias = self.auditorias_divergentes = 0
            self.auditoria_iniciada_em = None
        return True
