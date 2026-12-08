"""Cliente do portal: a ÚNICA porta de saída para a API da RotaCerta.

Toda requisição (login, renovação, lista, detalhe, verificação) passa por `_requisitar`, que aplica,
nesta ordem:
  1. circuit breaker  -> se o portal está caído, nem tenta (espera o tempo de resfriamento)
  2. sessão           -> garante um token válido (renova antes de expirar)
  3. ritmo            -> intervalo mínimo + respeito ao X-RateLimit-Remaining/Reset
  4. tentativas       -> até 4, com backoff exponencial + jitter; 429 respeita Retry-After
Há uma só thread no coletor, então nunca existem tentativas simultâneas nem rajadas paralelas.
"""

import json
import logging
import random
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.relogio import Relogio

log = logging.getLogger(__name__)

MAX_TENTATIVAS = 4
INTERVALO_MINIMO_S = 0.25
MARGEM_RATELIMIT = 2
# O Reset vem em segundos INTEIROS (arredondado). Esperar exatamente o Reset deixa a
# requisição no fio da navalha da reposição; a folga evita 429 por arredondamento.
FOLGA_RESET_S = 0.5
ESPERA_MAXIMA_429_S = 120.0
FALHAS_PARA_ABRIR = 5
RESFRIAMENTO_INICIAL_S = 15.0
RESFRIAMENTO_MAXIMO_S = 300.0
INTERVALO_MIN_LOGIN_S = 30.0
RENOVAR_ANTES_S = 30.0
ESPERA_CREDENCIAIS_S = 300.0
# O portal exige X-RC-Client com um identificador que ele reconheça (confirmado na sonda:
# valor próprio ou ausente -> 400 "cliente_nao_suportado"). O padrão é o do frontend web;
# se o portal mudar de versão, o cliente redescobre o valor no JavaScript público do portal.
CLIENTE_PADRAO = "portal-web/3.4.1"
INTERVALO_MIN_REDESCOBERTA_S = 600.0
USER_AGENT = "rotacerta-coletor/1.0 (integracao do desafio tecnico)"


# ---------- erros, por classe de tratamento ----------
class ErroPortal(Exception):
    """Base de todos os erros do portal."""


class ErroTemporario(ErroPortal):
    """Vale tentar de novo mais tarde (rede, 5xx, 429, manutenção, resposta inválida)."""


class ErroCircuitoAberto(ErroTemporario):
    def __init__(self, reabre_em: float) -> None:
        super().__init__("circuito aberto: portal considerado indisponível")
        self.reabre_em = reabre_em


class ErroPermanente(ErroPortal):
    """A mesma requisição vai falhar de novo (ex.: 400). Não repetir."""

    def __init__(self, status: int, codigo: str, mensagem: str) -> None:
        super().__init__(f"HTTP {status} {codigo}: {mensagem}")
        self.status, self.codigo = status, codigo


class ErroNaoEncontrado(ErroPermanente):
    """404 com corpo JSON de erro da API (evidência de que o recurso não existe)."""


class ErroIntervencao(ErroPortal):
    """Precisa de uma pessoa: credenciais inválidas, acesso encerrado."""

    def __init__(self, motivo: str) -> None:
        super().__init__(motivo)
        self.motivo = motivo


class Interrompido(Exception):
    """Parada pedida (SIGTERM) durante uma espera: a operação é abandonada antes de enviar
    a requisição. Não é falha do portal (não conta no circuit breaker)."""


@dataclass
class Resposta:
    dados: Any
    data_portal: datetime | None  # cabeçalho Date: o relógio do portal


@dataclass
class Metricas:
    requisicoes: int = 0
    respostas_429: int = 0
    falhas_seguidas: int = 0
    latencia_media_ms: float | None = None
    ratelimit_limite: int | None = None
    ratelimit_restante: int | None = None
    situacao: str = "desconhecida"  # ok | limitando | manutencao | instavel | fora | credenciais_invalidas
    circuito: str = "fechado"       # fechado | aberto | meio_aberto
    ultima_resposta_ok_em: datetime | None = None


def _json_ou_none(resposta: httpx.Response) -> Any:
    tipo = resposta.headers.get("content-type", "")
    if "json" not in tipo:
        return None
    try:
        # parse_float=Decimal: valores monetários exatos (sem erro de ponto flutuante).
        return json.loads(resposta.text, parse_float=Decimal)
    except ValueError:
        return None


def data_http(valor: str | None) -> datetime | None:
    """Converte um cabeçalho de data HTTP. Datas HTTP são SEMPRE GMT (RFC 9110), mas o
    parser devolve data sem fuso para "-0000" ou para cabeçalhos duplicados: assumimos UTC."""
    if not valor:
        return None
    primeira = ",".join(valor.split(",")[:2])  # duplicado chega como "data1, data2"
    try:
        data = parsedate_to_datetime(primeira)
    except (TypeError, ValueError):
        return None
    return data if data.tzinfo else data.replace(tzinfo=UTC)


def segundos_retry_after(valor: str | None, agora: datetime) -> float | None:
    """Retry-After pode ser um número de segundos OU uma data HTTP."""
    if not valor:
        return None
    valor = valor.strip()
    if valor.isdigit():
        return float(valor)
    data = data_http(valor)
    return None if data is None else max(0.0, (data - agora).total_seconds())


def segundos_reset(valor: str | None, agora: datetime) -> float | None:
    """X-RateLimit-Reset: observado como "segundos até reiniciar" (não confirmado).

    Por segurança, um valor enorme é tratado como horário Unix, e tudo é limitado a 60 s.
    """
    if not valor:
        return None
    try:
        numero = float(valor)
    except ValueError:
        return None
    if numero > 1e9:
        numero = numero - agora.timestamp()
    return min(max(numero, 0.0), 60.0)


class PortalClient:
    def __init__(self, base_url: str, login: str, senha: str, relogio: Relogio,
                 http: httpx.Client | None = None, cliente_id: str = CLIENTE_PADRAO,
                 timeout_conexao_s: float = 5.0, timeout_leitura_s: float = 15.0,
                 ao_evento: Callable[[str, str, str], None] | None = None,
                 aleatorio: random.Random | None = None) -> None:
        self._login, self._senha = login, senha
        self._relogio = relogio
        self._http = http or httpx.Client(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_leitura_s, connect=timeout_conexao_s),
        )
        if http is not None:
            self._http.base_url = base_url
        self._http.headers.update({
            "Accept": "application/json",
            "User-Agent": USER_AGENT,  # nos identificamos honestamente
            "X-RC-Client": cliente_id,  # exigido pelo protocolo do portal
        })
        self._ultima_redescoberta_mono: float | None = None
        self._ao_evento = ao_evento or (lambda nivel, tipo, msg: None)
        self._aleatorio = aleatorio or random.Random()
        self.metricas = Metricas()
        # Toda espera do cliente (ritmo, 429, backoff, intervalo de login) passa por aqui.
        # O coletor troca por uma espera que mantém o heartbeat e atende ao pedido de parada.
        self.esperar: Callable[[float], None] = relogio.dormir
        # sessão
        self._token: str | None = None
        self._token_expira_mono: float = 0.0
        self._ultimo_login_mono: float | None = None
        # ritmo
        self._ultima_requisicao_mono: float | None = None
        self._ratelimit_reset_ate_mono: float = 0.0
        # circuito
        self._reabre_em_mono: float = 0.0
        self._resfriamento_s: float = RESFRIAMENTO_INICIAL_S

    # ================= API pública =================
    def conta_estado(self) -> Resposta:
        return self._requisitar("GET", "/conta/estado")

    def listar(self, **params: Any) -> Resposta:
        return self._requisitar("GET", "/v2/entregas", params=params)

    def detalhe(self, codigo: str) -> Resposta:
        # Codificado: um código com "/", "?" ou "#" nunca pode virar outra rota.
        return self._requisitar("GET", f"/v2/entregas/{quote(codigo, safe='')}")

    def fechar(self) -> None:
        self._http.close()

    # ================= sessão =================
    def _garantir_sessao(self) -> None:
        agora = self._relogio.monotonico()
        if self._token and agora < self._token_expira_mono - RENOVAR_ANTES_S:
            return
        if self._token and self._renovar():
            return
        self._fazer_login()

    def _guardar_token(self, dados: dict[str, Any], data_portal: datetime | None) -> None:
        self._token = dados["access_token"]
        validade = 180.0
        try:
            expira = datetime.fromisoformat(dados["expira_em"])
            referencia = data_portal or self._relogio.agora()
            validade = max(0.0, (expira - referencia).total_seconds())
        except (KeyError, TypeError, ValueError):
            pass  # sem expira_em legível: assume os ~180 s observados
        self._token_expira_mono = self._relogio.monotonico() + validade

    def _renovar(self) -> bool:
        try:
            resposta = self._requisitar("POST", "/auth/renovar", autenticar=False)
        except ErroPermanente:
            self._ao_evento("aviso", "renovacao_falhou", "renovação recusada; fazendo login de novo")
            return False
        if not isinstance(resposta.dados, dict) or "access_token" not in resposta.dados:
            return False
        self._guardar_token(resposta.dados, resposta.data_portal)
        return True

    def _fazer_login(self) -> None:
        agora = self._relogio.monotonico()
        if self._ultimo_login_mono is not None:
            espera = self._ultimo_login_mono + INTERVALO_MIN_LOGIN_S - agora
            if espera > 0:
                self.esperar(espera)  # nunca martelar o login
        self._ultimo_login_mono = self._relogio.monotonico()
        try:
            resposta = self._requisitar("POST", "/auth/sessao", autenticar=False,
                                        corpo={"login": self._login, "senha": self._senha})
        except ErroPermanente as erro:
            if erro.status in (401, 403):
                self.metricas.situacao = "credenciais_invalidas"
                self._ao_evento("erro", "credenciais_invalidas",
                                "login recusado pelo portal: confira RC_LOGIN/RC_SENHA no .env")
                raise ErroIntervencao("credenciais_invalidas") from None
            raise
        dados = resposta.dados
        if not isinstance(dados, dict) or "access_token" not in dados:
            raise ErroTemporario("resposta de login sem access_token")
        self._guardar_token(dados, resposta.data_portal)
        self._ao_evento("info", "login", "sessão iniciada no portal")

    # ================= ritmo =================
    def _aguardar_vez(self) -> None:
        agora = self._relogio.monotonico()
        espera = 0.0
        if self._ultima_requisicao_mono is not None:
            espera = self._ultima_requisicao_mono + INTERVALO_MINIMO_S - agora
        restante = self.metricas.ratelimit_restante
        if restante is not None and restante <= MARGEM_RATELIMIT:
            espera = max(espera, self._ratelimit_reset_ate_mono + FOLGA_RESET_S - agora)
        if espera > 0:
            self.esperar(espera)
        self._ultima_requisicao_mono = self._relogio.monotonico()

    def _ler_ratelimit(self, resposta: httpx.Response) -> None:
        cab = resposta.headers
        try:
            if "x-ratelimit-limit" in cab:
                self.metricas.ratelimit_limite = int(cab["x-ratelimit-limit"])
            if "x-ratelimit-remaining" in cab:
                self.metricas.ratelimit_restante = int(cab["x-ratelimit-remaining"])
        except ValueError:
            pass
        reset = segundos_reset(cab.get("x-ratelimit-reset"), self._relogio.agora())
        if reset is not None:
            self._ratelimit_reset_ate_mono = self._relogio.monotonico() + reset

    def _backoff(self, tentativa: int) -> float:
        # exponencial (1, 2, 4, 8... até 60 s) com jitter: evita que muitos clientes voltem juntos
        return min(60.0, 2.0 ** tentativa) * self._aleatorio.uniform(0.5, 1.0)

    # ================= circuito =================
    def _verificar_circuito(self) -> None:
        if self.metricas.circuito == "aberto":
            if self._relogio.monotonico() < self._reabre_em_mono:
                raise ErroCircuitoAberto(self._reabre_em_mono)
            # resfriamento acabou: deixa passar UMA requisição de teste
            self.metricas.circuito = "meio_aberto"
            self._ao_evento("info", "circuito_meio_aberto", "testando se o portal voltou")

    def _sucesso(self) -> None:
        if self.metricas.circuito != "fechado":
            self._ao_evento("info", "circuito_fechado", "portal respondeu: retomando o ritmo normal")
        self.metricas.circuito = "fechado"
        self.metricas.falhas_seguidas = 0
        self._resfriamento_s = RESFRIAMENTO_INICIAL_S
        if self.metricas.situacao not in ("limitando",):
            self.metricas.situacao = "ok"
        self.metricas.ultima_resposta_ok_em = self._relogio.agora()

    def _falha(self, motivo: str) -> None:
        self.metricas.falhas_seguidas += 1
        meio_aberto = self.metricas.circuito == "meio_aberto"
        if meio_aberto or self.metricas.falhas_seguidas >= FALHAS_PARA_ABRIR:
            if meio_aberto:  # o teste falhou: espera o dobro da última vez
                self._resfriamento_s = min(self._resfriamento_s * 2, RESFRIAMENTO_MAXIMO_S)
            self.metricas.circuito = "aberto"
            self._reabre_em_mono = self._relogio.monotonico() + self._resfriamento_s
            if self.metricas.situacao not in ("manutencao",):
                self.metricas.situacao = "fora"
            self._ao_evento("erro", "circuito_aberto",
                            f"portal indisponível ({motivo}); nova tentativa em "
                            f"{self._resfriamento_s:.0f}s")
        elif self.metricas.situacao == "ok":
            self.metricas.situacao = "instavel"

    # ================= identificador do cliente =================
    def _redescobrir_cliente(self) -> bool:
        """Lê o identificador aceito no JavaScript público do portal (o mesmo que o navegador baixa).

        Limitado a uma vez a cada 10 min, para nunca virar um laço.
        """
        agora = self._relogio.monotonico()
        if (self._ultima_redescoberta_mono is not None
                and agora - self._ultima_redescoberta_mono < INTERVALO_MIN_REDESCOBERTA_S):
            return False
        self._ultima_redescoberta_mono = agora
        try:
            self._aguardar_vez()
            pagina = self._http.get("/", headers={"Accept": "text/html"})
            script = re.search(r'src="(/assets/index-[^"]+\.js)"', pagina.text)
            if not script:
                return False
            self._aguardar_vez()
            codigo = self._http.get(script.group(1), headers={"Accept": "*/*"}).text
            achado = re.search(r'"(portal-web/[0-9][0-9.]*)"', codigo)
        except httpx.HTTPError:
            return False
        if not achado or achado.group(1) == self._http.headers.get("X-RC-Client"):
            return False
        self._http.headers["X-RC-Client"] = achado.group(1)
        self._ao_evento("aviso", "cliente_atualizado",
                        f"portal passou a exigir X-RC-Client {achado.group(1)}; atualizado")
        return True

    # ================= núcleo =================
    def _requisitar(self, metodo: str, caminho: str, params: dict | None = None,
                    corpo: dict | None = None, autenticar: bool = True) -> Resposta:
        self._verificar_circuito()
        renovou_por_401 = False
        motivo = "desconhecido"
        # No meio-aberto, a requisição de teste é UMA só (sem tentativas extras).
        tentativas = 1 if self.metricas.circuito == "meio_aberto" and autenticar else MAX_TENTATIVAS
        for tentativa in range(tentativas):
            if autenticar:
                self._garantir_sessao()
            self._aguardar_vez()
            cabecalhos = {"Authorization": f"Bearer {self._token}"} if autenticar else {}
            inicio = self._relogio.monotonico()
            try:
                resposta = self._http.request(metodo, "/api/_" + caminho, params=params,
                                              json=corpo, headers=cabecalhos)
            except httpx.TimeoutException:
                motivo = "timeout"
            except httpx.TransportError as erro:
                motivo = f"conexão ({type(erro).__name__})"
            else:
                self._medir(inicio)
                self._ler_ratelimit(resposta)
                resultado = self._interpretar(resposta, caminho, autenticar, renovou_por_401)
                if isinstance(resultado, Resposta):
                    # Só uma resposta de DADOS prova que o portal voltou. Login/renovação
                    # funcionando não basta (a API de dados pode continuar fora).
                    if autenticar:
                        self._sucesso()
                    return resultado
                motivo, espera, renovou_por_401 = resultado
                if espera is not None:
                    self._ao_evento("aviso", "nova_tentativa",
                                    f"{metodo} {caminho}: {motivo}; aguardando {espera:.1f}s")
                    self.esperar(espera)
                    continue
            # falha de rede ou resposta inválida: backoff exponencial com jitter
            espera = self._backoff(tentativa)
            self._ao_evento("aviso", "nova_tentativa",
                            f"{metodo} {caminho}: {motivo}; tentativa {tentativa + 1}/"
                            f"{tentativas}, aguardando {espera:.1f}s")
            if tentativa < tentativas - 1:
                self.esperar(espera)
        self._falha(motivo)
        raise ErroTemporario(f"{metodo} {caminho}: {motivo} após {tentativas} tentativa(s)")

    def _medir(self, inicio: float) -> None:
        self.metricas.requisicoes += 1
        ms = (self._relogio.monotonico() - inicio) * 1000
        anterior = self.metricas.latencia_media_ms
        self.metricas.latencia_media_ms = ms if anterior is None else 0.9 * anterior + 0.1 * ms

    def _interpretar(self, resposta: httpx.Response, caminho: str, autenticar: bool,
                     renovou_por_401: bool) -> "Resposta | tuple[str, float | None, bool]":
        """Devolve Resposta (sucesso), ou (motivo, espera, renovou_por_401) para tentar de novo.

        espera=None significa "usar o backoff padrão". Erros sem nova tentativa são lançados.
        """
        status = resposta.status_code
        dados = _json_ou_none(resposta)
        tipo = resposta.headers.get("content-type", "")
        agora = self._relogio.agora()
        data_portal = data_http(resposta.headers.get("date"))

        if 200 <= status < 300:
            if dados is None:
                return ("resposta 200 que não é JSON válido", None, renovou_por_401)
            if self.metricas.situacao == "limitando":
                self.metricas.situacao = "ok"
            return Resposta(dados, data_portal)

        codigo = dados.get("erro", "") if isinstance(dados, dict) else ""
        mensagem = dados.get("mensagem", "") if isinstance(dados, dict) else ""

        if status == 401 and autenticar:
            if renovou_por_401:
                # já renovamos e o portal recusou de novo: força login novo na próxima tentativa
                self._token = None
                return ("401 repetido após renovar", 0.0, True)
            self._ao_evento("info", "token_expirado", "token expirado; renovando sessão")
            if not self._renovar():
                self._token = None
            return ("token expirado", 0.0, True)

        if status == 429:
            self.metricas.respostas_429 += 1
            self.metricas.situacao = "limitando"
            espera = (segundos_retry_after(resposta.headers.get("retry-after"), agora)
                      or segundos_reset(resposta.headers.get("x-ratelimit-reset"), agora)
                      or None)
            if espera is None:
                return ("429 sem indicação de espera", None, renovou_por_401)
            return ("429 limite de requisições", min(espera, ESPERA_MAXIMA_429_S), renovou_por_401)

        if status == 503 and "html" in tipo:
            self.metricas.situacao = "manutencao"
            return ("portal em manutenção (503)", None, renovou_por_401)

        if status >= 500:
            return (f"HTTP {status}", None, renovou_por_401)

        if status == 404:
            # Só o formato de erro da API ({erro, mensagem}) diz "este recurso não existe".
            # 404 em HTML ou em outro JSON (ex.: rota inexistente num proxy) não é prova.
            if isinstance(dados, dict) and "erro" in dados:
                raise ErroNaoEncontrado(404, codigo or "nao_encontrado", mensagem)
            return ("404 fora do formato de erro do portal", None, renovou_por_401)

        if status == 400 and codigo == "cliente_nao_suportado":
            if self._redescobrir_cliente():
                return ("identificador de cliente atualizado", 0.0, renovou_por_401)
            raise ErroIntervencao("cliente_nao_suportado")

        # demais 4xx (inclui 401/403 no login): repetir não adianta
        raise ErroPermanente(status, codigo or "erro", mensagem or f"HTTP {status}")
