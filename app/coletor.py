"""Processo do coletor: um laço, uma thread, um único cliente do portal.

Cada "volta" do laço faz um pouco de cada trabalho pendente (lotes pequenos), então uma fila
grande de históricos nunca impede o incremental, e todos dividem o mesmo ritmo de requisições.

    python -m app.coletor
"""

import logging
import signal
import sys
from dataclasses import dataclass

import psycopg

from app import config as configuracao
from app import repositorio as repo
from app.db import aplicar_esquema, conectar_com_espera
from app.portal import (
    ESPERA_CREDENCIAIS_S,
    ErroCircuitoAberto,
    ErroIntervencao,
    ErroTemporario,
    Interrompido,
    PortalClient,
)
from app.relogio import Relogio
from app.sync import Sincronizador

log = logging.getLogger("coletor")

INTERVALO_AUDITORIA_S = 30
ESPERA_APOS_ERRO_S = 5           # dobra a cada volta seguida com erro...
ESPERA_MAXIMA_APOS_ERROS_S = 300  # ...até 5 min (uma página sempre quebrada não vira martelada)
REPETIR_RECONCILIACAO_APOS_FALHA_S = 300
ESPERA_CONTA_NAO_LIBERADA_S = 30
ESPERA_ACESSO_ENCERRADO_S = 600  # a base segue na tela; só confere se o acesso foi reaberto
ESPERA_ERRO_INESPERADO_S = 30


@dataclass
class Agenda:
    """Próximo instante (monotônico) de cada tarefa periódica."""
    conta: float = 0.0
    incremental: float = 0.0
    verificacao: float = 0.0
    reconciliacao: float = 0.0
    auditoria: float = 0.0


class Coletor:
    def __init__(self, sync: Sincronizador, relogio: Relogio) -> None:
        self.sync = sync
        self.relogio = relogio
        self.agenda = Agenda()
        self.parar = False
        self.situacao_conta = "ok"
        # As esperas pedidas pelo portal (limite, 429, backoff) podem passar de 60 s: sem isto
        # o heartbeat envelhece e a tela mostraria "Coletor indisponível" com ele trabalhando.
        sync.portal.esperar = self._esperar_portal

    def dormir(self, segundos: float) -> None:
        """Dorme em fatias de 1 s, mantendo o heartbeat e atendendo ao pedido de parada."""
        fim = self.relogio.monotonico() + segundos
        while not self.parar and self.relogio.monotonico() < fim:
            self.relogio.dormir(min(1.0, fim - self.relogio.monotonico()))
            self._heartbeat()

    def _esperar_portal(self, segundos: float) -> None:
        """Espera pedida pelo cliente do portal: em fatias de 1 s, com heartbeat. Se a parada
        for pedida, abandona a operação ANTES da requisição (nada fica pela metade)."""
        fim = self.relogio.monotonico() + segundos
        while (falta := fim - self.relogio.monotonico()) > 0:
            if self.parar:
                raise Interrompido("parada pedida durante uma espera do portal")
            self.relogio.dormir(min(1.0, falta))
            self._heartbeat()

    def _heartbeat(self, situacao: str | None = None) -> None:
        try:
            self.sync.salvar_metricas(situacao)
        except psycopg.Error:
            log.warning("não foi possível gravar o heartbeat (banco indisponível?)")

    def volta(self) -> bool:
        """Uma volta do laço. Devolve True se houve trabalho (False = pode descansar)."""
        cfg = self.sync.cfg
        agora = self.relogio.monotonico()

        if agora >= self.agenda.conta:
            self.situacao_conta = self.sync.verificar_conta()
            espera = {"ok": cfg.intervalo_conta_s,
                      "acesso_encerrado": ESPERA_ACESSO_ENCERRADO_S}.get(
                          self.situacao_conta, ESPERA_CONTA_NAO_LIBERADA_S)
            self.agenda.conta = agora + espera
        if self.situacao_conta != "ok":
            self._heartbeat(self.situacao_conta)
            return False

        fase = repo.estado(self.sync.conn)["fase"]
        if fase == "carga_inicial":
            self._heartbeat("carga_inicial")
            terminou = self.sync.passo_carga()
            self.sync.processar_fila(cfg.lote_detalhes_carga)
            if terminou:
                self.agenda.incremental = self.agenda.verificacao = self.relogio.monotonico()
                self.agenda.reconciliacao = self.relogio.monotonico()
            return True

        trabalhou = False
        if agora >= self.agenda.incremental:
            # Agendado ANTES: se o ciclo falhar, ele espera o próximo intervalo (não a próxima volta).
            self.agenda.incremental = agora + cfg.intervalo_incremental_s
            self.sync.ciclo_incremental()
            trabalhou = True

        pendentes = self.sync.processar_fila(cfg.lote_detalhes_incremental)
        trabalhou = trabalhou or pendentes > 0
        self._heartbeat("historicos_pendentes" if pendentes else "operacional")

        agora = self.relogio.monotonico()
        if agora >= self.agenda.verificacao:
            self.agenda.verificacao = agora + cfg.intervalo_verificacao_s  # antes: ver acima
            self.sync.verificar_contagem()
            st = repo.estado(self.sync.conn)
            # Divergência em DUAS verificações seguidas antecipa a reconciliação,
            # respeitando um intervalo mínimo (não reagir a oscilações passageiras).
            ultima = st["ultima_reconciliacao_ok_em"]
            if st["divergencias_seguidas"] >= 2 and (
                    ultima is None or (self.relogio.agora() - ultima).total_seconds()
                    >= cfg.intervalo_min_reconciliacao_s):
                self.agenda.reconciliacao = agora
            trabalhou = True

        if agora >= self.agenda.reconciliacao:
            # Se falhar, só tenta de novo depois de uma pausa (o passe custa ~62 requisições).
            self.agenda.reconciliacao = agora + REPETIR_RECONCILIACAO_APOS_FALHA_S
            self.sync.reconciliar()
            self.agenda.reconciliacao = self.relogio.monotonico() + cfg.intervalo_reconciliacao_s
            trabalhou = True

        if pendentes == 0 and agora >= self.agenda.auditoria:
            self.sync.auditar_um()
            self.agenda.auditoria = agora + INTERVALO_AUDITORIA_S
        return trabalhou

    def executar(self) -> None:
        self.sync.retomar()
        self.sync.evento("info", "coletor_iniciado", "coletor iniciado")
        erros_seguidos = 0
        while not self.parar:
            try:
                if not self.volta():
                    self.dormir(1.0)
                erros_seguidos = 0
            except Interrompido:
                break  # parada pedida: a operação foi abandonada antes de qualquer gravação
            except ErroCircuitoAberto as erro:
                espera = max(1.0, erro.reabre_em - self.relogio.monotonico())
                self._heartbeat("aguardando_portal")
                self.dormir(espera)
            except ErroIntervencao as erro:
                self.sync.evento("erro", erro.motivo, "precisa de intervenção; nova tentativa em "
                                                     f"{ESPERA_CREDENCIAIS_S:.0f}s")
                self._heartbeat(erro.motivo)
                self.dormir(ESPERA_CREDENCIAIS_S)
            except ErroTemporario as erro:
                # Ciclo não concluído: nada avançou indevidamente; tenta de novo depois.
                # Erros seguidos espaçam as tentativas (5 s, 10 s, 20 s... até 5 min).
                erros_seguidos += 1
                espera = min(ESPERA_APOS_ERRO_S * 2 ** (erros_seguidos - 1),
                             ESPERA_MAXIMA_APOS_ERROS_S)
                self.sync.evento("aviso", "ciclo_interrompido",
                                 f"{erro}; nova tentativa em {espera:.0f}s")
                self._heartbeat("recuperando")
                self.dormir(espera)
            except psycopg.OperationalError:
                raise  # conexão com o banco caiu: main() reconecta
            except Exception as erro:  # noqa: BLE001 - defeito inesperado: registrar alto e seguir
                # Não é silencioso: vai com traceback para o log e como evento de erro no painel.
                # As transações garantem que nada ficou pela metade; o laço tenta de novo depois.
                log.exception("erro inesperado no coletor")
                self.sync.evento("erro", "erro_inesperado", f"{type(erro).__name__}: {erro}")
                self._heartbeat("recuperando")
                self.dormir(ESPERA_ERRO_INESPERADO_S)
        self._heartbeat("parado")
        self.sync.evento("info", "coletor_parado", "coletor encerrado normalmente")


class _Parada:
    """Pedido de parada (SIGTERM/SIGINT), compartilhado entre o handler e o laço."""
    pedida = False
    coletor: Coletor | None = None


def _rodar(conn: psycopg.Connection, cfg: configuracao.Config, relogio: Relogio,
           portal: PortalClient, avisos: list[Sincronizador]) -> None:
    aplicar_esquema(conn)
    sync = Sincronizador(conn, portal, relogio, cfg, parar=lambda: _Parada.pedida)
    avisos[:] = [sync]  # o portal passa a avisar eventos a este sincronizador (conexão nova)
    repo.atualizar_estado(conn, iniciado_em=relogio.agora())
    _Parada.coletor = Coletor(sync, relogio)
    _Parada.coletor.parar = _Parada.pedida
    _Parada.coletor.executar()


def _avisar(avisos: list[Sincronizador], nivel: str, tipo: str, mensagem: str) -> None:
    if avisos:
        avisos[0].evento(nivel, tipo, mensagem)
    else:
        log.info("%s: %s", tipo, mensagem)


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # não logar URLs/cabeçalhos
    cfg = configuracao.carregar()
    relogio = Relogio()

    def pedir_parada(*_):
        log.info("sinal de parada recebido; terminando a operação atual")
        _Parada.pedida = True
        if _Parada.coletor:
            _Parada.coletor.parar = True

    signal.signal(signal.SIGTERM, pedir_parada)
    signal.signal(signal.SIGINT, pedir_parada)

    # UM cliente do portal para a vida toda do processo: reconectar ao banco não pode zerar o
    # intervalo mínimo entre logins, o estado do circuit breaker nem o ritmo das requisições.
    avisos: list[Sincronizador] = []
    portal = PortalClient(
        cfg.base_url, cfg.login, cfg.senha, relogio, cliente_id=cfg.cliente_id,
        timeout_conexao_s=cfg.timeout_conexao_s, timeout_leitura_s=cfg.timeout_leitura_s,
        ao_evento=lambda nivel, tipo, msg: _avisar(avisos, nivel, tipo, msg))
    try:
        while not _Parada.pedida:
            conn = conectar_com_espera(cfg.database_url, relogio, parar=lambda: _Parada.pedida)
            try:
                _rodar(conn, cfg, relogio, portal, avisos)
                return
            except psycopg.OperationalError:
                # O estado está todo no banco: ao reconectar, o trabalho continua de onde parou.
                log.exception("conexão com o banco perdida; reconectando")
                avisos.clear()
                relogio.dormir(3)
            finally:
                conn.close()
    finally:
        portal.fechar()


if __name__ == "__main__":
    main()
