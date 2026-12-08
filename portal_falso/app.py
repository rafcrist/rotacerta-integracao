"""Portal falso: imita a API interna do portal da RotaCerta, só com dados SINTÉTICOS.

Serve para:
- testes automatizados (rodando em memória, com relógio falso);
- ensaiar falhas que não devemos provocar no portal real (429, 5xx, manutenção, lentidão...);
- plano B da demonstração (docker compose --profile falso).

Controles (só existem aqui): /_controle/... permitem injetar falhas e alterar entregas.
"""

import asyncio
import os
import random
import secrets
import string
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.relogio import Relogio

BRT = timezone(timedelta(hours=-3))

STATUS_FLUXO = ["aguardando_coleta", "coletada", "em_transferencia", "em_rota_entrega", "entregue"]
STATUS_FINAIS = {"entregue", "devolvida", "cancelada"}
OCORRENCIA_DO_STATUS = {
    "aguardando_coleta": ("entrega_registrada", "Entrega registrada no sistema da transportadora"),
    "coletada": ("coleta_realizada", "Coleta realizada no remetente"),
    "em_transferencia": ("saida_filial", "Objeto em transferência para a unidade de destino"),
    "em_rota_entrega": ("saiu_para_entrega", "Objeto saiu para entrega ao destinatário"),
    "entregue": ("entrega_realizada", "Entrega realizada"),
    "ocorrencia": ("destinatario_ausente", "Destinatário ausente"),
    "devolvida": ("devolucao", "Objeto devolvido ao remetente"),
    "cancelada": ("cancelamento", "Entrega cancelada pelo embarcador"),
}
CIDADES = [("São Paulo", "SP"), ("Campinas", "SP"), ("Curitiba", "PR"), ("Recife", "PE"),
           ("Salvador", "BA"), ("Fortaleza", "CE"), ("Porto Alegre", "RS"), ("Goiânia", "GO"),
           ("Belo Horizonte", "MG"), ("Natal", "RN"), ("Manaus", "AM"), ("Vitória", "ES")]
NOMES = ["Mercado Alfa Ltda.", "Farmácia Beta ME", "Empório Gama S.A.", "Distribuidora Delta EIRELI",
         "Supermercado Épsilon Ltda.", "Atacado Zeta ME", "Loja Eta S.A.", "Comercial Teta Ltda."]


def _iso(instante: datetime) -> str:
    return instante.astimezone(BRT).isoformat(timespec="seconds")


@dataclass
class Falha:
    tipo: str            # 429, 429_sem_retry, 500, 503_html, json_invalido, html_200, vazio,
                         # lento, item_invalido, detalhe_antigo, sem_ocorrencias, codigo_errado,
                         # token_expirado, 404_html, valor_gigante (passa no contrato, o banco
                         # recusa), zerado (lista vazia com total 0: "portal vazio" falso)
    rota: str = ""       # prefixo do caminho (ex.: "/v2/entregas"); vazio = qualquer rota de dados
    vezes: int = 1
    segundos: float = 0  # para "lento"


@dataclass
class Mundo:
    relogio: Relogio
    login: str
    senha: str
    token_ttl_s: int = 180
    limite: int = 40
    janela_s: int = 10
    liberado: bool = True
    encerrado: bool = False
    cliente_aceito: str = "portal-web/3.4.1"  # o portal real exige X-RC-Client conhecido
    # "janela" = 40 por janela fixa de 10 s; "balde" = token bucket (40 fichas, repõe
    # 1 a cada `reposicao_s`), que é o que a sonda sugere para o portal real.
    modo_limite: str = "janela"
    reposicao_s: float = 1.5
    reset_ate_cheio: bool = False  # balde: Reset = até a próxima ficha (False) ou até encher (True)
    fichas: float = 40.0
    ultima_reposicao: float = 0.0
    entregas: dict[str, dict[str, Any]] = field(default_factory=dict)
    versoes_antigas: dict[str, dict[str, Any]] = field(default_factory=dict)
    tokens: dict[str, float] = field(default_factory=dict)      # token -> expira (monotônico)
    renovacoes: set[str] = field(default_factory=set)            # cookies de renovação válidos
    falhas: list[Falha] = field(default_factory=list)
    janela_inicio: float = 0.0
    janela_usadas: int = 0
    contagem_requisicoes: int = 0
    contagem_429: int = 0
    logins: int = 0
    aleatorio: random.Random = field(default_factory=lambda: random.Random(42))

    # ---------- dados ----------
    def _codigo(self) -> str:
        letras = string.ascii_uppercase + string.digits
        while True:
            codigo = "RC" + "".join(self.aleatorio.choice(letras) for _ in range(10))
            if codigo not in self.entregas:
                return codigo

    def nova_entrega(self, criado_em: datetime | None = None) -> dict[str, Any]:
        agora = criado_em or self.relogio.agora()
        origem = self.aleatorio.choice(CIDADES)
        destino = self.aleatorio.choice(CIDADES)
        tipo, descricao = OCORRENCIA_DO_STATUS["aguardando_coleta"]
        entrega = {
            "codigo_rastreio": self._codigo(),
            "nota_fiscal": str(self.aleatorio.randint(100000, 999999)),
            "pedido_cliente": f"PED-{self.aleatorio.randint(100000, 999999)}",
            "destinatario": {"nome": self.aleatorio.choice(NOMES), "cidade": destino[0], "uf": destino[1]},
            "origem": {"cidade": origem[0], "uf": origem[1]},
            "peso_kg": round(self.aleatorio.uniform(1, 800), 2),
            "volumes": self.aleatorio.randint(1, 30),
            "valor_mercadoria": round(self.aleatorio.uniform(100, 50000), 2),
            "valor_frete": round(self.aleatorio.uniform(20, 2000), 2),
            "status": "aguardando_coleta",
            "previsao_entrega": (agora + timedelta(days=self.aleatorio.randint(2, 7))).date().isoformat(),
            "entregue_em": None,
            "criado_em": _iso(agora),
            "atualizado_em": _iso(agora),
            "canal_venda": self.aleatorio.choice(["loja_virtual", "marketplace", "televendas"]),
            "ocorrencias": [{"tipo": tipo, "descricao": descricao,
                             "local": f"Unidade {origem[0]}/{origem[1]}", "ocorrido_em": _iso(agora)}],
        }
        self.entregas[entrega["codigo_rastreio"]] = entrega
        return entrega

    def popular(self, quantidade: int) -> None:
        """Cria entregas espalhadas nos últimos 60 dias, em estágios variados (inclui finalizadas)."""
        agora = self.relogio.agora()
        for _ in range(quantidade):
            criado = agora - timedelta(minutes=self.aleatorio.randint(10, 60 * 24 * 60))
            entrega = self.nova_entrega(criado)
            passos = self.aleatorio.randint(0, 5)
            instante = criado
            for _ in range(passos):
                instante += timedelta(minutes=self.aleatorio.randint(1, 120))
                if instante >= agora:
                    break
                self._avancar(entrega, instante)

    def _avancar(self, entrega: dict[str, Any], instante: datetime, status: str | None = None) -> None:
        if status is None:
            atual = entrega["status"]
            if atual in STATUS_FINAIS:
                return
            if atual == "ocorrencia":
                status = "em_rota_entrega"
            elif self.aleatorio.random() < 0.05:
                status = self.aleatorio.choice(["ocorrencia", "devolvida", "cancelada"])
            else:
                status = STATUS_FLUXO[STATUS_FLUXO.index(atual) + 1]
        self.versoes_antigas[entrega["codigo_rastreio"]] = _copia(entrega)
        tipo, descricao = OCORRENCIA_DO_STATUS.get(status, ("atualizacao", "Atualização"))
        entrega["status"] = status
        entrega["atualizado_em"] = _iso(instante)
        if status == "entregue":
            entrega["entregue_em"] = _iso(instante)
        entrega["ocorrencias"].append({"tipo": tipo, "descricao": descricao,
                                       "local": f"{entrega['destinatario']['cidade']}/"
                                                f"{entrega['destinatario']['uf']}",
                                       "ocorrido_em": _iso(instante)})

    def avancar(self, codigo: str | None = None, status: str | None = None) -> dict[str, Any] | None:
        candidatas = [e for e in self.entregas.values() if e["status"] not in STATUS_FINAIS]
        entrega = self.entregas.get(codigo) if codigo else (
            self.aleatorio.choice(candidatas) if candidatas else None)
        if entrega:
            self._avancar(entrega, self.relogio.agora(), status)
        return entrega

    def corrigir_ocorrencia_sem_atualizar(self, codigo: str) -> None:
        """Muda uma ocorrência antiga SEM mudar atualizado_em (caso difícil de detectar)."""
        self.entregas[codigo]["ocorrencias"][0]["descricao"] += " (corrigida)"

    # ---------- representação ----------
    @staticmethod
    def resumo(entrega: dict[str, Any]) -> dict[str, Any]:
        r = {k: v for k, v in entrega.items() if k != "ocorrencias"}
        r["ultima_ocorrencia"] = entrega["ocorrencias"][-1] if entrega["ocorrencias"] else None
        return r

    # ---------- falhas ----------
    def proxima_falha(self, caminho: str) -> Falha | None:
        for falha in self.falhas:
            if caminho.startswith(falha.rota):
                falha.vezes -= 1
                if falha.vezes <= 0:
                    self.falhas.remove(falha)
                return falha
        return None


def _copia(obj: Any) -> Any:
    import copy
    return copy.deepcopy(obj)


def criar_app(relogio: Relogio | None = None, quantidade: int = 0, login: str = "teste",
              senha: str = "segredo-teste", semente: int = 42, simulacao: bool = False,
              **opcoes: Any) -> FastAPI:
    mundo = Mundo(relogio=relogio or Relogio(), login=login, senha=senha,
                  aleatorio=random.Random(semente), **opcoes)
    mundo.janela_inicio = mundo.ultima_reposicao = mundo.relogio.monotonico()
    mundo.popular(quantidade)

    @asynccontextmanager
    async def ciclo_de_vida(_app: FastAPI):
        tarefa = asyncio.create_task(_simular(mundo)) if simulacao else None
        yield
        if tarefa:
            tarefa.cancel()

    app = FastAPI(lifespan=ciclo_de_vida)
    app.state.mundo = mundo

    def erro(status: int, codigo: str, mensagem: str, cabecalhos: dict | None = None) -> JSONResponse:
        return JSONResponse({"erro": codigo, "mensagem": mensagem}, status_code=status, headers=cabecalhos)

    @app.middleware("http")
    async def limite_e_falhas(request: Request, call_next):
        caminho = request.url.path
        if not caminho.startswith("/api/_"):  # controles e arquivos estáticos
            return await call_next(request)
        mundo.contagem_requisicoes += 1
        if request.headers.get("x-rc-client") != mundo.cliente_aceito:
            return erro(400, "cliente_nao_suportado", "Cliente não suportado.")
        agora = mundo.relogio.monotonico()
        if mundo.modo_limite == "balde":
            mundo.fichas = min(mundo.limite, mundo.fichas
                               + (agora - mundo.ultima_reposicao) / mundo.reposicao_s)
            mundo.ultima_reposicao = agora
            excedeu = mundo.fichas < 1
            if not excedeu:
                mundo.fichas -= 1
            faltam = (mundo.limite - mundo.fichas) if mundo.reset_ate_cheio else (1 - mundo.fichas % 1)
            reset = max(1, int(faltam * mundo.reposicao_s + 0.999))
            restante = int(mundo.fichas)
        else:
            if agora - mundo.janela_inicio >= mundo.janela_s:
                mundo.janela_inicio, mundo.janela_usadas = agora, 0
            mundo.janela_usadas += 1
            reset = max(1, int(mundo.janela_inicio + mundo.janela_s - agora + 0.999))
            restante = max(0, mundo.limite - mundo.janela_usadas)
            excedeu = mundo.janela_usadas > mundo.limite
        cab = {"X-RateLimit-Limit": str(mundo.limite),
               "X-RateLimit-Remaining": str(restante),
               "X-RateLimit-Reset": str(reset),
               "Date": format_datetime(mundo.relogio.agora().astimezone(UTC), usegmt=True)}
        if excedeu:
            mundo.contagem_429 += 1
            return erro(429, "limite_excedido", "Muitas requisições", {**cab, "Retry-After": str(reset)})

        rota = caminho.removeprefix("/api/_")
        falha = None if rota.startswith("/auth") else mundo.proxima_falha(rota)
        if falha:
            request.state.falha = falha
            if falha.tipo == "429":
                mundo.contagem_429 += 1
                return erro(429, "limite_excedido", "Muitas requisições", {**cab, "Retry-After": "2"})
            if falha.tipo == "429_sem_retry":
                mundo.contagem_429 += 1
                return erro(429, "limite_excedido", "Muitas requisições", cab)
            if falha.tipo == "500":
                return erro(500, "erro_interno", "Erro interno", cab)
            if falha.tipo == "503_html":
                return HTMLResponse("<html><body><h1>Portal em manutenção</h1></body></html>", 503)
            if falha.tipo == "html_200":
                return HTMLResponse("<html><body>Página de erro inesperada</body></html>", 200)
            if falha.tipo == "json_invalido":
                return Response('{"itens": [', media_type="application/json", headers=cab)
            if falha.tipo == "404_html":
                return HTMLResponse("<html>Not Found</html>", 404)
            if falha.tipo == "token_expirado":
                return erro(401, "token_expirado", "Token expirado", cab)
            if falha.tipo == "lento":
                await asyncio.sleep(falha.segundos)
        resposta = await call_next(request)
        for chave, valor in cab.items():
            resposta.headers[chave] = valor
        return resposta

    def autenticado(request: Request) -> bool:
        cabecalho = request.headers.get("authorization", "")
        token = cabecalho.removeprefix("Bearer ").strip()
        expira = mundo.tokens.get(token)
        return expira is not None and mundo.relogio.monotonico() < expira

    def emitir_token() -> dict[str, Any]:
        token = secrets.token_urlsafe(24)
        mundo.tokens[token] = mundo.relogio.monotonico() + mundo.token_ttl_s
        expira_em = mundo.relogio.agora() + timedelta(seconds=mundo.token_ttl_s)
        return {"access_token": token, "expira_em": _iso(expira_em), "liberado": mundo.liberado}

    def sem_token() -> JSONResponse:
        return erro(401, "token_expirado", "Sessão expirada")

    # ---------- autenticação ----------
    @app.post("/api/_/auth/sessao")
    async def sessao(request: Request):
        try:
            corpo = await request.json()
        except Exception:
            return erro(400, "corpo_invalido", "JSON inválido")
        if corpo.get("login") != mundo.login or corpo.get("senha") != mundo.senha:
            return erro(401, "credenciais_invalidas", "Login ou senha inválidos")
        mundo.logins += 1
        cookie = secrets.token_urlsafe(16)
        mundo.renovacoes.add(cookie)
        resposta = JSONResponse(emitir_token())
        resposta.set_cookie("rc_rt", cookie, httponly=True, path="/api/_/auth")
        return resposta

    @app.post("/api/_/auth/renovar")
    async def renovar(request: Request):
        if request.cookies.get("rc_rt") not in mundo.renovacoes:
            return erro(401, "sessao_invalida", "Sessão inválida")
        return JSONResponse(emitir_token())

    @app.post("/api/_/auth/sair")
    async def sair(request: Request):
        mundo.renovacoes.discard(request.cookies.get("rc_rt", ""))
        return JSONResponse({})

    # ---------- dados ----------
    @app.get("/api/_/conta/estado")
    async def conta_estado(request: Request):
        if not autenticado(request):
            return sem_token()
        return {"nome_empresa": "Empresa Sintética Ltda.", "login": mundo.login,
                "liberado": mundo.liberado, "encerrado": mundo.encerrado,
                "fim_em": _iso(mundo.relogio.agora() + timedelta(days=1))}

    @app.get("/api/_/v2/entregas")
    async def listar(request: Request, pagina: int = 1, por_pagina: int = 20, status: str = "",
                     busca: str = "", uf_destino: str = "", atualizado_desde: str = "",
                     ordenar: str = "-criado_em"):
        if not autenticado(request):
            return sem_token()
        por_pagina = max(1, min(por_pagina, 50))
        itens = list(mundo.entregas.values())
        if status:
            itens = [e for e in itens if e["status"] == status]
        if uf_destino:
            itens = [e for e in itens if e["destinatario"]["uf"] == uf_destino]
        if busca:
            b = busca.lower()
            itens = [e for e in itens if b in e["codigo_rastreio"].lower() or b in e["nota_fiscal"]
                     or b in e["destinatario"]["nome"].lower()]
        if atualizado_desde:
            try:
                desde = datetime.fromisoformat(atualizado_desde.replace(" ", "+"))
            except ValueError:
                return erro(400, "parametro_invalido", "atualizado_desde inválido")
            itens = [e for e in itens if datetime.fromisoformat(e["atualizado_em"]) >= desde]
        campo = ordenar.lstrip("-")
        if campo not in {"criado_em", "atualizado_em"}:
            return erro(400, "parametro_invalido", "ordenar inválido")
        itens.sort(key=lambda e: (datetime.fromisoformat(e[campo]), e["codigo_rastreio"]),
                   reverse=ordenar.startswith("-"))
        total = len(itens)
        total_paginas = (total + por_pagina - 1) // por_pagina
        fatia = [mundo.resumo(e) for e in itens[(pagina - 1) * por_pagina: pagina * por_pagina]]
        falha = getattr(request.state, "falha", None)
        if falha and falha.tipo == "vazio":
            fatia = []
        if falha and falha.tipo == "item_invalido" and fatia:
            fatia[0] = {**fatia[0], "atualizado_em": "ontem"}
        if falha and falha.tipo == "valor_gigante" and fatia:
            fatia[0] = {**fatia[0], "peso_kg": 1e15}
        if falha and falha.tipo == "zerado":
            return {"itens": [], "pagina": pagina, "por_pagina": por_pagina, "total": 0,
                    "total_paginas": 0}
        return {"itens": fatia, "pagina": pagina, "por_pagina": por_pagina,
                "total": total, "total_paginas": total_paginas}

    @app.get("/api/_/v2/entregas/{codigo}")
    async def detalhe(request: Request, codigo: str):
        if not autenticado(request):
            return sem_token()
        entrega = mundo.entregas.get(codigo)
        if entrega is None:
            return erro(404, "nao_encontrada", "Entrega não encontrada")
        falha = getattr(request.state, "falha", None)
        if falha and falha.tipo == "detalhe_antigo" and codigo in mundo.versoes_antigas:
            entrega = mundo.versoes_antigas[codigo]
        corpo = {**mundo.resumo(entrega), "ocorrencias": entrega["ocorrencias"]}
        if falha and falha.tipo == "sem_ocorrencias":
            corpo.pop("ocorrencias")
        if falha and falha.tipo == "codigo_errado":
            corpo["codigo_rastreio"] = "RCOUTRACOISA"
        if falha and falha.tipo == "valor_gigante":
            corpo["peso_kg"] = 1e15
        return corpo

    # ---------- arquivos públicos (de onde o identificador do cliente pode ser lido) ----------
    @app.get("/")
    async def pagina_inicial():
        return HTMLResponse('<html><head><script type="module" src="/assets/index-falso.js">'
                            '</script></head><body><div id="root"></div></body></html>')

    @app.get("/assets/index-falso.js")
    async def javascript():
        return Response(f'const HN="{mundo.cliente_aceito}";', media_type="text/javascript")

    # ---------- controles (só no portal falso) ----------
    @app.post("/_controle/cliente")
    async def controle_cliente(versao: str):
        mundo.cliente_aceito = versao
        return {"cliente_aceito": versao}

    @app.post("/_controle/falha")
    async def controle_falha(request: Request):
        corpo = await request.json()
        mundo.falhas.append(Falha(**corpo))
        return {"ok": True, "falhas": len(mundo.falhas)}

    @app.post("/_controle/nova")
    async def controle_nova():
        return mundo.resumo(mundo.nova_entrega())

    @app.post("/_controle/avancar")
    async def controle_avancar(codigo: str | None = None, status: str | None = None):
        entrega = mundo.avancar(codigo, status)
        return mundo.resumo(entrega) if entrega else {}

    @app.post("/_controle/remover")
    async def controle_remover(codigo: str):
        return {"removida": mundo.entregas.pop(codigo, None) is not None}

    @app.post("/_controle/conta")
    async def controle_conta(liberado: bool = True, encerrado: bool = False):
        mundo.liberado, mundo.encerrado = liberado, encerrado
        return {"liberado": liberado, "encerrado": encerrado}

    @app.get("/_controle/estatisticas")
    async def controle_estatisticas():
        return {"entregas": len(mundo.entregas), "requisicoes": mundo.contagem_requisicoes,
                "respostas_429": mundo.contagem_429, "logins": mundo.logins}

    return app


async def _simular(mundo: Mundo) -> None:
    """Modo demonstração: a cada poucos segundos surgem entregas e outras avançam."""
    while True:
        await asyncio.sleep(5)
        if mundo.aleatorio.random() < 0.4:
            mundo.nova_entrega()
        for _ in range(mundo.aleatorio.randint(1, 3)):
            mundo.avancar()


def app_do_ambiente() -> FastAPI:
    """Usado pelo uvicorn no Docker: uvicorn --factory portal_falso.app:app_do_ambiente"""
    return criar_app(
        quantidade=int(os.environ.get("FALSO_QUANTIDADE", "300")),
        login=os.environ.get("FALSO_LOGIN") or "teste",
        senha=os.environ.get("FALSO_SENHA") or "segredo-teste",
        simulacao=os.environ.get("FALSO_SIMULACAO") == "1",
    )

