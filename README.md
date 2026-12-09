# Integração RotaCerta

Aplicação local que copia **todas** as entregas do portal da RotaCerta (inclusive as finalizadas), com o histórico completo de ocorrências, para uma base PostgreSQL própria; mantém essa base sincronizada em tempo próximo ao real; e mostra os dados numa tela web somente leitura.

O portal não tem API documentada, limita requisições, falha de propósito e às vezes sai do ar. A aplicação foi desenhada para **nunca perder nem duplicar dados** nessas condições e para ser um cliente educado com o portal.

- Arquitetura detalhada e decisões: [`docs/ARQUITETURA.md`](docs/ARQUITETURA.md)
- O que descobrimos sobre a API: [`docs/NOTAS-PORTAL.md`](docs/NOTAS-PORTAL.md)
- Como a IA foi usada: [`USO-DA-IA.md`](USO-DA-IA.md)

---

## Como rodar

Pré-requisito: Docker com Docker Compose v2.

### 1. Credenciais (uma vez)

As credenciais ficam **só** no arquivo `.env`, que está no `.gitignore`. No Windows, o script abaixo pede o login e a senha (sem mostrá-la na tela) e gera senhas aleatórias para os papéis do banco:

```powershell
powershell -ExecutionPolicy Bypass -File .\configurar-env.ps1
```

Em outro sistema, copie `.env.example` para `.env` e preencha. Rodar o script de novo troca só o login e a senha do portal: as senhas do banco são mantidas, porque o volume do Postgres foi criado com elas.

### 2. Subir

```powershell
docker compose up --build
```

- Tela: <http://127.0.0.1:8000> (publicada só no `127.0.0.1`).
- Painel de saúde: <http://127.0.0.1:8000/saude>.
- Logs do coletor: `docker compose logs -f coletor`.

A tela funciona desde o primeiro segundo e mostra o progresso da carga. **A primeira carga completa leva cerca de 2 horas** (medido em 08/12: 1h53). O portal sustenta cerca de 40 requisições por minuto, e o coletor divide esse orçamento entre a carga e o acompanhamento, que já roda durante ela. Isso é proposital: ver [Limite de requisições](#limite-de-requisições) e [Resultado da primeira carga real](#resultado-da-primeira-carga-real).

### Comandos do dia a dia

| Comando | Efeito |
|---|---|
| `docker compose up --build` | Sobe tudo. Se já houver dados, **continua de onde parou**. |
| `docker compose stop` | Para sem perder nada (o coletor termina a transação em andamento). |
| `docker compose restart coletor` | Reinicia só o coletor; ele retoma a carga ou a fila. |
| `docker compose down` | Remove os containers. **Os dados continuam** no volume. |
| `docker compose down -v` | ⚠️ **Destrutivo:** apaga o volume do banco. Use para começar de uma base vazia. |

### Backup da base

```powershell
New-Item -ItemType Directory -Force dados_locais
docker compose exec -T postgres pg_dump -U postgres -Fc -f /tmp/rotacerta.dump rotacerta
docker compose cp postgres:/tmp/rotacerta.dump dados_locais\rotacerta.dump
```

`dados_locais/` e `*.dump` estão no `.gitignore`: cópias de dados reais nunca vão para o repositório. (No PowerShell 5.1, não use `>` para isso: ele regrava a saída como texto e corrompe o arquivo.)

### Rodar com o portal falso (sem tocar no portal real)

O repositório inclui um portal falso ([`portal_falso/app.py`](portal_falso/app.py)) que imita a API, **só com dados sintéticos**, e simula alterações a cada 5 s. O arquivo `falso.env` só troca o endereço do portal, e o nome de projeto separado (`-p`) dá a ele **um banco próprio**, sem misturar com a base real:

```powershell
docker compose -p rotacerta-falso --env-file .env --env-file falso.env --profile falso up --build
```

Tela em <http://127.0.0.1:8000> (pare a outra pilha antes, porque a porta é a mesma). O portal falso fica em <http://127.0.0.1:8080>.

O portal falso aceita as mesmas credenciais do `.env`. Ele também tem rotas de controle (`/_controle/falha`, `/_controle/nova`, `/_controle/avancar`…) para provocar 429, 500, manutenção, respostas inválidas etc. durante uma demonstração.

### Testes

```powershell
docker compose --profile testes run --rm testes
```

Os testes rodam contra um PostgreSQL real (base `rotacerta_teste`, separada) e contra o portal falso em memória, com um relógio falso: uma "queda de 1 hora" roda em segundos. São **101 testes**, a maioria sobre falhas: 429 com e sem `Retry-After`, 500, manutenção, JSON quebrado, HTML com status 200, timeout, conexão caindo, token expirando, renovação recusada, credenciais inválidas, entrega nova no meio da paginação, resposta antiga chegando depois da nova, histórico corrigido sem mudança de horário, interrupção antes e depois do commit, reinício no meio da carga, queda longa do portal, entrega removida, banco fora do ar, tentativa de escrita pela web, e os casos achados numa auditoria independente do código (entrega problemática travando a fila, item que o banco recusa, "portal vazio" de uma resposta só, coletor parecendo morto durante esperas longas).

---

## Arquitetura

```mermaid
flowchart LR
    P[Portal RotaCerta<br/>API JSON /api/_] -- HTTPS, 1 requisição por vez,<br/>ritmo preventivo --> C
    subgraph Docker Compose
      C[coletor<br/>Python, 1 thread] -- papel rc_coletor<br/>leitura e escrita --> DB[(PostgreSQL 16)]
      W[web<br/>FastAPI + Jinja] -- papel rc_web<br/>somente leitura --> DB
    end
    U[Navegador] -- 127.0.0.1:8000 --> W
```

São **dois processos independentes** que só se falam pelo banco:

- **Coletor** ([`app/coletor.py`](app/coletor.py), [`app/sync.py`](app/sync.py), [`app/portal.py`](app/portal.py)): o único que fala com o portal e o único que escreve. Um laço de uma thread que, a cada volta, faz um pouco de cada tarefa (carga, fila de históricos, incremental, verificações) e grava um *heartbeat*.
- **Web** ([`app/web/main.py`](app/web/main.py)): só lê o banco, com um papel que **não tem permissão de escrita** (há um teste que tenta escrever e verifica a recusa). Se o coletor ou o portal caírem, a tela continua servindo a base e diz claramente o que está acontecendo.

**Tecnologia:** Python 3.12, FastAPI, Jinja, httpx, psycopg 3, Pydantic 2 e PostgreSQL 16, com dependências fixadas em `requirements.txt`. Sem Redis, fila externa, framework de frontend ou microsserviços: a fila é uma tabela do Postgres e a tela é HTML renderizado no servidor com um pouco de JavaScript para a atualização automática. Cada peça a mais seria mais uma coisa para cair, configurar e explicar.

### Modelo de dados ([`app/schema.sql`](app/schema.sql))

| Tabela | Papel |
|---|---|
| `entregas` | Uma linha por `codigo_rastreio` (chave primária: é isso que impede duplicidade). Campos do manual em colunas tipadas (`NUMERIC` para dinheiro e peso, `TIMESTAMPTZ` para instantes), `status` cru como o portal manda, `versao_hash`, `dados_brutos` em JSONB (preserva campos que o portal acrescentar) e colunas de presença (`suspeita_ausencia_em`, `ausente_desde`). |
| `ocorrencias` | Histórico. Chave `(codigo_rastreio, seq)`. |
| `fila_historico` | Fila persistente de históricos a buscar, com prioridade, tentativas e próxima tentativa. Sobrevive a reinícios. |
| `sync_estado` | Uma linha só: fase, checkpoint da carga, marca d'água, heartbeat e métricas do portal. |
| `verificacoes`, `eventos` | Resultado das verificações de integridade e últimos eventos do coletor (podados). |

Internamente tudo é UTC; a conversão para o horário de Brasília acontece só na tela.

---

## Como o portal foi descoberto

1. **Login manual no navegador** (feito por mim; a IA nunca digitou a senha) e inspeção da aba de rede: a tela de entregas chama uma API JSON em `/api/_`.
2. **Leitura do JavaScript público do portal** para achar as rotas, os parâmetros (`pagina`, `por_pagina` até 50, `status`, `busca`, `uf_destino`, `atualizado_desde`, `ordenar`), o fluxo de sessão (`/auth/sessao`, `/auth/renovar` com cookie), o formato dos erros e o tratamento de manutenção (503 com HTML).
3. **Sonda conservadora**: cerca de 20 requisições espaçadas, **sem provocar falhas nem 429**, para confirmar o que o código sugeria e medir o que ele não dizia:
   - toda chamada exige o cabeçalho `X-RC-Client` com o identificador do frontend; sem ele, `400 cliente_nao_suportado`;
   - o limite se comporta como um **balde de fichas** (40 fichas, reposição de ~1 a cada 1,5 s);
   - `atualizado_desde` inclui o próprio instante;
   - 2 de 6 requisições comuns deram HTTP 500 sem motivo;
   - o token dura cerca de 3 minutos.

Tudo está em [`docs/NOTAS-PORTAL.md`](docs/NOTAS-PORTAL.md), separado em **confirmado**, **observado** e **hipótese**. O repositório não contém nenhuma resposta real do portal: os testes e o portal falso usam só dados sintéticos.

---

## Sincronização

### Carga inicial
- Percorre a lista inteira **sem filtro de status** (inclui entregadas, devolvidas e canceladas), 50 por página, em ordem `-criado_em`.
  - Por que essa ordem: entregas novas entram no **topo**, então uma entrega criada no meio da carga só causa repetição (que o upsert absorve) e nunca um buraco.
- Cada página é gravada **na mesma transação** que o checkpoint da página. Se o processo morrer, ele volta uma página e continua. Repetir é inofensivo.
- Cada entrega gravada entra na fila de históricos. O detalhe (uma requisição por entrega) traz o histórico completo.
- O horário de início da carga é anotado com o **relógio do portal** (cabeçalho `Date`) e vira a primeira marca d'água: nada do que mudar durante a carga escapa do incremental.

### Atualização contínua (a cada 30 s)
- `atualizado_desde = marca d'água − 120 s` (sobreposição de segurança), em ordem `-atualizado_em`. Na ordem crescente, uma entrega alterada no meio da paginação poderia ser **pulada**; na decrescente o pior caso é repetir.
- A marca d'água só avança depois que **todas** as páginas deram certo, nunca volta para trás, e é limitada ao relógio do portal + 5 min (um horário errado no futuro não a empurra).
- Entregas alteradas entram na fila com **prioridade 0**. A fila serve metade do lote para as recentes e a outra metade para a mais antiga pendente, em ordem de chegada. Assim nenhuma tarefa fica esperando para sempre (*starvation*).
- Uma entrega problemática (detalhe com erro, inválido ou que o banco recusa) recebe *backoff* próprio, de 30 s até 1 h, **sem travar as outras**.

### Reconciliação (a cada 30 min, ou quando a contagem diverge duas vezes seguidas)
Um passe completo pela lista que compara o **conjunto de códigos** e o **hash do conteúdo** de cada entrega com a base. O que estiver faltando é inserido; o que estiver diferente é corrigido. Cada página tem até 3 tentativas: o portal falha de propósito, e perder o passe inteiro por uma página desperdiçaria o orçamento. Se mesmo assim falhar, a próxima tentativa é 5 min depois.

---

## Duplicidade e atualização: as regras de versão

- **Uma linha por código**, garantida pela chave primária e por upsert. Repetir uma página, um detalhe ou a carga inteira não cria nada novo.
- A versão de uma entrega é o par **`(atualizado_em, hash dos campos do manual)`**. Ao receber uma entrega:

| Situação | O que acontece |
|---|---|
| Código novo | Insere |
| `atualizado_em` mais novo | Atualiza |
| `atualizado_em` mais antigo | **Ignora**: uma resposta atrasada nunca sobrescreve um dado mais novo |
| Mesmo horário e mesmo hash | Nada (só marca "visto") |
| Mesmo horário e **hash diferente** | Conflito: o portal mudou o conteúdo sem mudar o horário. Vai para a fila; o detalhe decide |

- A lista **nunca** apaga campos que só o detalhe traz.
- O histórico é trocado **inteiro, numa transação**: ou fica o antigo completo, ou o novo completo. Um detalhe mais antigo que o histórico já gravado é descartado.
- Um detalhe sem o campo `ocorrencias` é rejeitado (não apaga o histórico gravado). Já um histórico vazio (`[]`) é legítimo.
- **Nada é apagado.** Uma entrega que some do portal vira *suspeita* depois de uma reconciliação **completa** e só é marcada *ausente* quando, **depois disso**, o detalhe responde **404 no formato de erro da API** (`{erro, mensagem}`; um 404 em HTML ou o JSON de uma rota inexistente não servem). Mesmo assim ela continua na base, marcada na tela.
- Um `total` que despenca de uma vez (menos da metade das entregas da base) é tratado como resposta inválida: um único "portal vazio" não vira milhares de suspeitas.

---

## Sessão

- Login em `POST /auth/sessao`. O token dura cerca de 3 minutos e é **renovado antes de expirar** (faltando 30 s) por `POST /auth/renovar`, que usa o cookie de renovação.
- Se mesmo assim chegar um `401 token_expirado`, o coletor renova e repete a requisição **uma vez**. Se a renovação for recusada, faz login de novo.
- Logins têm intervalo mínimo de 30 s entre si: nunca há um laço de login. Há um único cliente HTTP por processo: reconectar ao banco não zera esse intervalo nem o *circuit breaker*.
- Credenciais inválidas viram o estado **"credenciais inválidas"** (intervenção humana), com nova tentativa no máximo a cada 5 min, para não bloquear a conta.
- **Identificação:** o portal só aceita `X-RC-Client` com o identificador do próprio frontend, então o enviamos; a identificação honesta do coletor vai no `User-Agent`. Se o portal trocar de versão e passar a recusar o identificador, o coletor o relê no JavaScript público do portal (no máximo uma vez a cada 10 min).
- Token, cookie e senha nunca vão para os logs.

## Limite de requisições

O objetivo é **não receber 429**, e não apenas tratá-lo.

- **Uma requisição por vez**, com intervalo mínimo de 250 ms.
- O coletor lê `X-RateLimit-Remaining` e `X-RateLimit-Reset` de cada resposta. Quando restam 2 fichas ou menos, ele espera `Reset + 0,5 s`. A folga existe porque o `Reset` vem arredondado em segundos inteiros; sem ela, um teste com o limite em balde gerava 76 respostas 429 em 278 requisições, e com ela, zero.
- Se ainda assim vier um 429, o coletor respeita o `Retry-After` (em segundos **ou** em data HTTP); na falta dele, usa o `Reset`; na falta dos dois, *backoff*. Tudo limitado a 120 s.
- O painel mostra as requisições feitas, os 429 recebidos, a latência média e o ritmo observado.
- **Concorrência foi descartada de propósito:** o gargalo é o limite do portal, não a latência. Na carga real, a latência média ficou em ~0,8 s; mesmo assim, uma requisição por vez daria mais de 50 por minuto, acima das ~40 permitidas. A carga real rodou a 39,5 req/min, ou seja, no teto. Paralelizar só geraria 429.

## Falhas do portal

Há uma hierarquia única, para que os mecanismos não briguem entre si:

1. **Dentro de uma requisição** (até 4 tentativas): timeout, conexão caída, 5xx, 503 de manutenção, JSON inválido e HTML com status 200 são tentados de novo com *backoff* exponencial com *jitter*. Um 4xx inesperado é erro permanente: não adianta insistir.
2. **Entre requisições (*circuit breaker*):** 5 operações seguidas falhando abrem o circuito. Nenhuma requisição sai durante uma espera que começa em 15 s e dobra até 5 min. Depois, a próxima requisição vai **uma única vez**: se der certo, o circuito fecha; se falhar, reabre com o dobro da espera.
   - Só respostas de **dados** fecham o circuito. Antes, um login bem-sucedido fechava, e um teste de queda de 1 hora mostrou 651 requisições; com a correção, ficou abaixo de 120.
   - Ao voltar, o ritmo preventivo continua valendo, então **não há rajada** de requisições.
3. **Validação (Pydantic):** cada resposta é validada antes de tocar no banco. Uma página com estrutura inválida falha inteira e o progresso não avança. Um item inválido isolado é pulado sem derrubar a página; se a entrega já é conhecida, o detalhe dela vai para a fila. Um detalhe com outro código é rejeitado.
4. **Transações:** nenhuma transação fica aberta durante uma requisição HTTP. Cada unidade (página e checkpoint; detalhe, histórico e fila; marca d'água) é atômica. Matar o coletor a qualquer momento não deixa nada pela metade.
5. **Banco fora do ar:** o coletor espera e reconecta. A web mostra uma página 503 amigável.
6. **Erro inesperado no código:** vai para o log com o traceback e para o painel como evento de erro, e o laço tenta de novo em 30 s. Ele não é engolido em silêncio, e o coletor não morre.
7. **Falhas que se repetem:** voltas seguidas com erro espaçam as tentativas (5 s, 10 s, 20 s… até 5 min). Uma página sempre quebrada não vira uma requisição a cada 5 s.
8. **Conta:** `liberado: false` faz o coletor aguardar; `encerrado: true` faz parar de coletar (a conta é conferida só a cada 10 min), e a tela continua servindo a base.
9. **Esperas longas e parada:** toda espera do cliente (ritmo, 429, *backoff*) grava o heartbeat a cada segundo, então o painel não mostra "Coletor indisponível" com o coletor trabalhando. Um `docker compose stop` interrompe a espera antes de enviar a requisição.

## Resultado da primeira carga real

Primeira carga contra o portal real, com a base vazia, em 08/12/2026 (horário de Brasília). Os números foram tirados do banco e do painel `/saude`.

| | |
|---|---|
| Início → fim (lista + todos os históricos) | 01:57 → ~03:50 (**~1h53**) |
| Entregas | **3.094** (o portal tinha 3.051 na sonda e foi crescendo durante a carga) |
| Ocorrências (históricos) | **15.711** |
| Entregas sem histórico / histórico atrasado | **0 / 0** |
| Códigos repetidos | **0** (a chave primária impede) |
| Requisições ao portal | **4.548** (~39,5 por minuto) |
| Respostas 429 | **0** |
| Logins | **1** (as renovações do token usaram `/auth/renovar`) |
| *Circuit breaker* | ficou fechado; 0 falhas seguidas no fim |
| Latência média | ~0,8 s |

**Falhas reais que apareceram e foram absorvidas sozinhas:**
- 500, 502 e 503 aleatórios: centenas de novas tentativas dentro da requisição (os eventos são podados, então só os mais recentes ficaram guardados).
- Em 4 casos, um detalhe falhou nas 4 tentativas. A volta foi interrompida, a tarefa voltou para a fila com espera e, depois, passou.
- O token expirou várias vezes, e a sessão foi renovada sem novo login.

**Por que levou mais que a estimativa de 60 a 80 min:** a estimativa contava só a carga (~3.150 requisições). Durante a carga, o coletor também roda o acompanhamento a cada 30 s, a contagem a cada 5 min, as reconciliações e as novas tentativas. Isso somou ~1.400 requisições a mais, todas dentro do mesmo limite de ~40 por minuto. É proposital: a base já fica atual enquanto a carga anda.

**Verificações logo depois da carga (03:52):**
- Identidade: 3.094 códigos no portal. Faltava 1 na base, uma entrega criada durante o passe, que já foi incorporada. Nenhum código da base ficou sem aparecer no portal.
- Conteúdo: 0 entregas precisaram de correção.
- Contagem por status: diferenças de ±1 aparecem quando uma entrega muda de status no meio da conferência, e somem na conferência seguinte. É a limitação descrita em ["A base é igual ao portal?"](#a-base-é-igual-ao-portal-verificação-em-3-níveis).

Um backup da base ficou em `dados_locais/rotacerta.dump`, fora do Git (ver [Backup da base](#backup-da-base)).

---

## "A base é igual ao portal?" (verificação em 3 níveis)

Contagens iguais não provam bases iguais. Por isso há três níveis, cada um com o escopo declarado na tela:

| Nível | O que compara | Custo |
|---|---|---|
| 1. Contagem (a cada 5 min) | Total e contagem por status, portal × base | ~9 requisições |
| 2. Identidade (reconciliação) | Conjunto de códigos: faltando na base e faltando no portal | Um passe pela lista (~62) |
| 3. Conteúdo | Hash dos campos de cada entrega, no mesmo passe, mais uma **auditoria rotativa** de históricos (1 detalhe a cada 30 s quando a fila está vazia) | Contagem: 0 extra; auditoria: ~2 req/min |

**Limitação assumida:** a API não oferece um *snapshot* consistente (a coleção muda durante a paginação), então **ninguém consegue provar igualdade absoluta num instante**. A tela nunca afirma isso: ela mostra quando cada nível passou, o que encontrou e o escopo de cada um.

## Saúde da sincronização

O painel `/saude` separa **quatro perguntas** que costumam ser misturadas:

1. **A aplicação responde?** (web e banco)
2. **O coletor está vivo?** (*heartbeat* de menos de 60 s; se o coletor morrer, a tela diz "Coletor indisponível" em vez de continuar mostrando o último "ok")
3. **O portal está disponível?** (ok, limitando, manutenção, indisponível, credenciais inválidas, acesso encerrado)
4. **Os dados estão atuais e completos?** (idade do último incremental; carga, fila, pendências, verificações)

**Busca:** por código de rastreio (parcial), nota fiscal (exata) ou destinatário (parcial).

A faixa no topo de todas as páginas resume essas dimensões numa situação só ("Operacional", "Sincronizando", "Históricos pendentes", "Portal em manutenção", "Coletor indisponível"…). A lista e a faixa se atualizam a cada 15 s sem recarregar a página, sem perder filtros e sem perder a rolagem. A página de detalhe não se recarrega sozinha: ela avisa quando há dados novos.

---

## Segurança

- Credenciais só em variáveis de ambiente, no `.env` (fora do Git). Existe um `.env.example` sem valores. O histórico do Git foi verificado antes do envio.
- Token, cookie e senha nunca aparecem em logs; a configuração esconde a senha até na representação em texto.
- SQL sempre parametrizado. HTML com escape automático (há um teste com conteúdo malicioso vindo do "portal").
- **Menor privilégio:** a web usa o papel `rc_web`, que só tem `SELECT`. O Postgres não publica porta. A tela é publicada só em `127.0.0.1`. Os containers da aplicação rodam com um usuário sem privilégios.
- Dependências com versões fixadas.
- Nenhum dado real do portal no repositório.

---

## O que ficou de fora (e por quê)

- **Concorrência:** o gargalo é o limite do portal. Mais conexões só trariam 429.
- **Botão "sincronizar agora":** exigiria um canal da web para o coletor, e a web deixaria de ser somente leitura. O coletor já sincroniza a cada 30 s.
- **Comparar todos os históricos a cada verificação:** seriam ~3000 requisições por verificação, o que é irresponsável com o portal. A auditoria rotativa cobre a base aos poucos.
- **Atualização ao vivo por WebSocket/SSE:** o `fetch` a cada 15 s basta para o caso.
- **Indicadores de negócio e gráficos:** o manual não pede.
- **Registro de alterações por entrega** (o que mudou e quando): seria o próximo passo.

## Possíveis evoluções

- Registro de alterações por entrega (auditoria de mudanças de status).
- Métricas em formato Prometheus e alertas (ex.: coletor parado, 429 recebidos, fila envelhecendo).
- Ajuste automático do ritmo pelo histórico de `X-RateLimit-*`.
- Se o portal oferecesse um cursor, `ETag` ou *webhooks*, trocar a reconciliação periódica por eles.
- Migrações versionadas do esquema (hoje o esquema é idempotente e aplicado na subida).

---

## Estrutura

```
app/
  portal.py        cliente HTTP: sessão, ritmo, tentativas, circuit breaker, validação de transporte
  modelos.py       contratos Pydantic e hashes de versão
  repositorio.py   SQL: regras de versão, fila, ausência, estado
  sync.py          carga inicial, incremental, fila, reconciliação, verificações, auditoria
  coletor.py       laço principal, agenda, heartbeat, parada graciosa
  web/             FastAPI + Jinja (lista, detalhe, saúde)
  schema.sql       esquema do banco
portal_falso/      imitação da API com dados sintéticos e falhas sob comando
db/init/           criação dos papéis rc_coletor e rc_web
tests/             testes (Postgres real + portal falso + relógio falso)
docs/              arquitetura e notas do portal
```
