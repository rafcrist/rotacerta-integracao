# Arquitetura consolidada: integração com o portal da RotaCerta

Versão 2 (07/12/2026), atualizada em 08/12 com a sonda no portal real e o que os testes revelaram. Este documento **substitui** o desenho anterior. Ele incorpora a revisão crítica feita pelo Rafael (integridade, versionamento, fila, ausência, validação, observabilidade, segurança e prazo).

Referências: manual do candidato e `docs/NOTAS-PORTAL.md`.

---

## 0. O que sabemos e com que grau de certeza

| Categoria | Itens |
|---|---|
| **Confirmado** (visto no código do portal ou em respostas reais) | API JSON em `/api/_`. Login por `POST /auth/sessao` com `{login, senha}`, que devolve `access_token` e `expira_em`. Renovação por `POST /auth/renovar` usando o cookie. 401 com `erro: token_expirado` dispara a renovação. 503 com `text/html` significa manutenção. Lista em `/v2/entregas` com `pagina`, `por_pagina` (máximo de 50), `status`, `busca`, `uf_destino`, `atualizado_desde` e `ordenar` (`-criado_em`, `-atualizado_em`, `atualizado_em`). Detalhe em `/v2/entregas/{codigo}` com o array `ocorrencias`. `/conta/estado` traz `liberado`, `encerrado` e `fim_em`. Cabeçalhos `X-RateLimit-Limit: 40`, `-Remaining` e `-Reset`. O formato de erro é `{erro, mensagem}`. **Toda chamada exige `X-RC-Client` com o identificador do frontend** (`portal-web/3.4.1`); outro valor ou a ausência dá `400 cliente_nao_suportado`. `atualizado_desde` é inclusivo (`>=`). |
| **Observado em amostras** (provável, mas não garantido) | O token dura cerca de 180 s. O limite se comporta como **balde de fichas**: 40 fichas e reposição de cerca de 1 a cada 1,5 s (~40 req/min sustentadas); `X-RateLimit-Reset` vem em segundos inteiros. A renovação não traz cabeçalhos de limite. HTTP 500 aleatório (2 de 6 na sonda). `ultima_ocorrencia.ocorrido_em` é igual a `atualizado_em`. Os horários vêm com `-03:00`. O histórico vem em ordem cronológica. `total` ficou em cerca de 3051. |
| **Hipóteses ainda não verificadas** | Se existe ordenação secundária estável quando há empate de horário. Se o 429 envia `Retry-After` (não provocamos 429 no portal real). Se o login conta no limite. Quanto tempo dura o cookie de renovação. Se entregas podem ser removidas. Se o detalhe de uma entrega removida responde 404. |
| **Limitações impostas pela API** | Não há cursor nem retrato instantâneo consistente (*snapshot*): paginar uma coleção que muda **não garante completude num único passe**. O histórico exige uma requisição por entrega. Não existe filtro de limite superior de data. Não existe versão nem ETag por registro, só `atualizado_em`. |
| **Garantias da nossa aplicação** | Ver a seção 9. Em resumo: nunca duplica, nunca regride uma versão, nunca apaga dado por causa de uma resposta ruim e nunca avança o progresso sem ter gravado. A **convergência** (a base acaba igual ao portal) depende de reconciliações periódicas e não é instantânea. |

---

## 1. Intenção, prioridades e perfil

Os requisitos do manual estão no apêndice A. Prioridades, na ordem: manual > integridade > confiabilidade > respeito ao portal > recuperação automática > simplicidade > testabilidade > observabilidade > manutenibilidade > experiência do usuário.

O código precisa ser explicável pelo Rafael (C, Python e algoritmos; iniciante em web e banco de dados). **Não entram** Redis, Celery, React, filas externas nem Prometheus.

## 2. Arquitetura

```
 Portal RotaCerta ◄──HTTP── coletor ──SQL (role rc_coletor, leitura e escrita)──► PostgreSQL ◄──SQL (role rc_web, só leitura)── web (FastAPI+Jinja) ◄── navegador
 (ou portal_falso)          (1 processo,                                          (volume pgdata)                                (127.0.0.1:8000)
                             1 thread)
```

- **coletor:** um processo com uma thread e um laço de trabalho. É o **único** ponto de contato com o portal e o único que grava. Por ter uma thread só, não existem tentativas simultâneas nem disputa entre mecanismos.
- **web:** só lê. Nunca chama o portal. Continua funcionando com o portal fora.
- **postgres:** não é exposto fora da rede do Compose. Os papéis do banco são criados por um script de inicialização.
- **portal_falso:** um perfil do Compose (`--profile falso`) usado nos testes e como plano B. Usa apenas dados sintéticos.
- **testes:** um serviço do Compose que roda o pytest contra um Postgres de teste.

## 3. Bibliotecas (escolhidas e justificadas)

| Biblioteca | Por quê |
|---|---|
| `httpx` (síncrono) | Timeouts separados de conexão e leitura. Permite injetar um transporte, então os testes rodam o portal falso em memória. |
| `psycopg` 3 | SQL explícito, sem ORM, com parâmetros. Fácil de explicar. |
| `pydantic` v2 | Contratos de dados explícitos, `Decimal` e datas com fuso, campos extras preservados. |
| `fastapi` + `jinja2` + `uvicorn` | Páginas geradas no servidor, sem etapa de build. |
| `pytest` | Testes. |
| `ruff` | Verificação de estilo (rápida, sem custo para o Rafael). |
| *Descartados* | `mypy`: custo de tempo maior que o ganho no prazo, mas as dicas de tipo ficam. SQLAlchemy: o SQL cru é mais fácil de explicar. Concorrência: só entra se uma medição justificar (seção 10). |

## 4. Modelo de dados

Todo instante é `TIMESTAMPTZ` (guardado em UTC; a conversão para o horário de Brasília acontece só na tela). Datas puras são `DATE`. Dinheiro é `NUMERIC(14,2)`. Peso é `NUMERIC(12,3)`.

**`entregas`**: estado atual de cada entrega.
- `codigo_rastreio TEXT PK`
- Campos do manual (todos):
  - `nota_fiscal`, `pedido_cliente`
  - `destinatario_nome`, `destinatario_cidade`, `destinatario_uf`
  - `origem_cidade`, `origem_uf`
  - `peso_kg`, `volumes`, `valor_mercadoria`, `valor_frete`
  - `status TEXT NOT NULL` (cru, como o portal envia), `previsao_entrega DATE`, `entregue_em TIMESTAMPTZ`
  - `criado_em_portal`, `atualizado_em_portal TIMESTAMPTZ NOT NULL`
- `versao_hash TEXT NOT NULL`: SHA-256 do JSON normalizado dos **campos principais**, ou seja, os campos comuns à lista e ao detalhe. A `ultima_ocorrencia` fica de fora porque é derivada do histórico.
- `dados_brutos JSONB NOT NULL`: o último objeto principal recebido, **sem** as `ocorrencias`. Campos novos são preservados.
- `ultima_ocorrencia JSONB`: guardada para detectar mudanças no histórico sem gastar requisição.
- `historico_versao TIMESTAMPTZ`: o `atualizado_em` do detalhe que gerou o histórico gravado. Nulo significa que o histórico nunca foi baixado.
- `historico_hash TEXT`, `historico_verificado_em TIMESTAMPTZ`: usados pela auditoria rotativa.
- Presença:
  - `primeira_vez_vista_em`, `ultima_vez_vista_em TIMESTAMPTZ NOT NULL`
  - `suspeita_ausencia_em TIMESTAMPTZ`
  - `ausente_desde TIMESTAMPTZ`
- Índices:
  - `(status)`
  - `(atualizado_em_portal DESC)`
  - `(criado_em_portal DESC)` (ordem da tela)
  - `(historico_verificado_em NULLS FIRST)`
  - `(nota_fiscal)`
  - `lower(destinatario_nome)` com `text_pattern_ops` (busca)

**`ocorrencias`**: histórico.
- `codigo_rastreio TEXT REFERENCES entregas ON DELETE CASCADE`, `seq INT`
- `tipo`, `descricao`, `local`, `ocorrido_em TIMESTAMPTZ`, `dados_brutos JSONB`
- `PK (codigo_rastreio, seq)`

**`fila_historico`**: fila persistente de detalhes a buscar. É uma tabela própria para que dê para mostrar e explicar a fila como fila.
- `codigo_rastreio TEXT PK REFERENCES entregas`
- `versao_esperada TIMESTAMPTZ NOT NULL`: o `atualizado_em` que motivou a entrada na fila. O detalhe precisa ser pelo menos dessa versão.
- `prioridade SMALLINT NOT NULL`: 0 = mudança detectada no acompanhamento; 1 = carga inicial, reconciliação ou auditoria.
- `pendente_desde TIMESTAMPTZ NOT NULL`, `tentativas INT NOT NULL DEFAULT 0`, `proxima_tentativa_em TIMESTAMPTZ NOT NULL`, `ultimo_erro TEXT`
- Índice `(proxima_tentativa_em, prioridade, pendente_desde)`.

Por que cada campo existe:
- `versao_esperada` detecta um detalhe desatualizado.
- `tentativas` e `proxima_tentativa_em` evitam que uma entrega problemática trave a fila.
- `pendente_desde` garante a ordem de chegada e a idade da tarefa mais antiga no painel.
- `ultimo_erro` permite diagnóstico.
- Nada além disso.

**`sync_estado`**: uma linha só (`id = 1`), com colunas tipadas.
- `fase` (`carga_inicial` | `incremental`)
- `carga_pagina`, `carga_iniciada_em` (horário do **portal**)
- `marca_dagua TIMESTAMPTZ`
- `ultimo_incremental_ok_em`, `ultima_reconciliacao_ok_em`, `ultima_resposta_ok_em`
- `heartbeat_em`
- `situacao_portal`, `situacao_coletor`, `circuito` (`fechado` | `aberto` | `meio_aberto`)
- `falhas_seguidas`, `requisicoes_total`, `respostas_429_total`, `latencia_media_ms`
- `ratelimit_limite`, `ratelimit_restante`

**`verificacoes`**: uma linha por verificação feita.
- `id`, `tipo` (`contagem` | `identidade` | `conteudo` | `auditoria_historico`)
- `iniciada_em`, `concluida_em`, `completa BOOL`
- `escopo TEXT`, `resultado JSONB`

**`eventos`**: os últimos 500 eventos do coletor (`em`, `nivel`, `tipo`, `mensagem`), podados automaticamente.

**Papéis do banco:** `rc_coletor` (dono das tabelas) e `rc_web` (só `SELECT`).

## 5. Regras de versão (o coração da integridade)

A **versão** de um registro é o par `(atualizado_em, versao_hash)`. Ao receber um objeto principal, seja da lista ou do detalhe:

| Situação | Ação |
|---|---|
| Entrega não existe | Insere e coloca na fila (prioridade 1). |
| `recebido.atualizado_em > gravado.atualizado_em` | Atualiza os campos principais. Se a `ultima_ocorrencia` mudou ou o histórico está desatualizado, coloca na fila. |
| Horários iguais **e** mesmo hash | Não faz nada; só atualiza `ultima_vez_vista_em`. |
| Horários iguais **e** hash diferente | **Conflito com o mesmo horário.** A API não fornece outro critério de desempate. Política determinística: **aceita o recebido** (vence a última leitura) **e coloca na fila com prioridade 0**, para que o detalhe confirme. Registra o evento `conflito_mesma_versao`. |
| `recebido.atualizado_em < gravado.atualizado_em` | **Resposta antiga:** descarta, preserva o gravado e registra `resposta_antiga`. |

Pontos importantes:
- **A lista nunca escreve no histórico** nem em `historico_*`.
- **O detalhe** atualiza os campos principais pela mesma regra e, **na mesma transação**, substitui o histórico. Isso só acontece se `detalhe.atualizado_em >= fila.versao_esperada` e `>= entregas.historico_versao`.
  - Se o detalhe for mais antigo do que o esperado: o histórico **não** é tocado, a tarefa continua na fila com `tentativas + 1` e um *backoff*, e o evento `detalhe_desatualizado` é registrado.
- Um histórico **ausente** (sem a chave `ocorrencias`) é uma resposta inválida. Um histórico **vazio** (`[]`) é legítimo e pode ser gravado.

## 6. Algoritmos

### 6.1 Laço principal (com uma única thread)
Cada volta do laço:
1. Grava o heartbeat.
2. Consulta o estado da conta, se a última consulta tiver mais de 5 min.
3. Executa o trabalho da fase:
   - **carga inicial:** 1 página da lista, depois um lote de até 10 detalhes;
   - **incremental:** um ciclo incremental a cada 30 s, um lote de até 20 detalhes, uma verificação de contagem a cada 5 min, uma reconciliação a cada 30 min (com intervalo mínimo de 10 min entre reconciliações disparadas) e uma auditoria de 1 histórico a cada 30 s quando a fila está vazia.
   - Incremental, verificação e reconciliação são **agendados antes de rodar**: uma falha espera a próxima janela (reconciliação: 5 min), e não a próxima volta.
   - Erros temporários em voltas seguidas espaçam as tentativas: 5 s, 10 s, 20 s… até 5 min.
4. Se não houver trabalho, dorme em fatias de 1 s, verificando o pedido de desligamento.

As esperas pedidas pelo cliente do portal (ritmo, 429, *backoff*, intervalo de login) também dormem em fatias de 1 s **gravando o heartbeat**: uma reconciliação (~100 s no ritmo do portal) ou uma espera de 429 não fazem o coletor parecer morto.

Todas as requisições passam pelo mesmo `PortalClient`, que tem o mesmo controle de ritmo. Como o trabalho é intercalado em lotes pequenos, **uma fila grande de detalhes não bloqueia o incremental**.

### 6.2 Carga inicial
- Lista com `ordenar=-criado_em&por_pagina=50&pagina=N`.
  - A data de criação não muda, então a ordem é estável.
  - Entregas novas entram no topo e empurram as outras: o pior caso é repetir uma entrega, nunca pular.
  - **Uma remoção** durante a carga, ou um empate de horário com ordem instável (não verificado), pode fazer **uma entrega ser pulada**. Isso é compensado pela verificação de identidade da reconciliação (6.5). **Não afirmamos completude num único passe.**
- Por página, numa transação: upsert dos itens, entrada na fila e `carga_pagina = N + 1`. Ao reiniciar, a carga retoma em `carga_pagina − 1` (uma página de sobreposição).
- A carga termina quando `N > total_paginas`, relido a cada página. Ao terminar: `marca_dagua = carga_iniciada_em` (horário do portal, tirado do cabeçalho `Date` da primeira resposta) e `fase = incremental`. A primeira reconciliação roda logo depois.

### 6.3 Incremental
- `atualizado_desde = marca_dagua − sobreposição` (2 min, configurável).
- **`ordenar=-atualizado_em`** (do mais novo para o mais antigo). *Mudança em relação à versão 1:* na ordem crescente, uma entrega atualizada no meio da paginação vai para o fim e **desloca as outras para trás, podendo pular uma**. Na ordem decrescente, uma entrega atualizada vai para o topo (que já foi lido), o que só gera repetição. A atualização em si é pega no ciclo seguinte, porque seu horário é posterior à marca.
- Percorre todas as páginas. **Se qualquer página falhar, o ciclo é abortado e a marca não avança.**
- Ao concluir: `nova_marca = max(atualizado_em visto)`, limitada a `Date do portal + 5 min`. Horários anormalmente no futuro **não** empurram a marca e geram o evento `horario_anomalo`. A marca **nunca recua**. A gravação é transacional.
- Os empates de horário e a inclusão ou não do próprio instante pelo filtro ficam cobertos pela sobreposição de 2 min e pela gravação idempotente.

### 6.4 Trabalhador de detalhes (a fila)
- Lote de N tarefas com `proxima_tentativa_em <= agora`:
  - **até metade** do lote com prioridade 0 (mudanças recentes), em ordem de `pendente_desde`;
  - **o resto** com qualquer prioridade, em ordem de `pendente_desde` (a mais antiga primeiro).
  - Isso garante que mudanças recentes andem rápido **e** que nenhuma tarefa antiga fique esperando para sempre (sem *starvation*), já que a metade "por ordem de chegada" sempre avança.
- Para cada tarefa: `GET` do detalhe **fora de qualquer transação**. Depois, numa transação, aplica as regras da seção 5 e remove a tarefa ou reagenda.
- **Erros por tarefa** (404, detalhe inválido ou desatualizado, valor que o banco recusa): `tentativas + 1`, `proxima_tentativa_em = agora + min(2^tentativas × 30 s, 1 h)` e `ultimo_erro`. **Uma tarefa problemática não trava as outras.**
- **Erros temporários** (rede, 5xx, 404 estranho) **também adiam a tarefa** antes de interromper o lote: não dá para saber se a falha é do portal inteiro ou só do detalhe daquela entrega, e sem o adiamento ela voltaria sempre à frente da fila e travaria todas as outras (achado da auditoria independente). Numa queda geral, o custo é pequeno: o *circuit breaker* abre depois de 5 falhas, e só essas poucas tarefas ganham *backoff*. Com o **circuito aberto**, nada é adiado.
- Um 404 só vira **evidência de ausência** se a entrega já era suspeita (6.6); caso contrário, é tratado como erro da tarefa.

### 6.5 Verificação de integridade em três níveis
A tela mostra cada nível **separadamente**, com horário e escopo. Nunca mostramos "Base = portal" como garantia absoluta.

1. **Contagem** (a cada 5 min, cerca de 9 requisições com `por_pagina=1`):
   - total e contagem por status do portal versus a base (sem contar ausentes confirmadas);
   - mais os números locais: históricos pendentes, suspeitas de ausência, ausentes confirmadas e tarefas com erro.
   - Uma divergência **em duas verificações seguidas** dispara uma reconciliação (respeitando o intervalo mínimo de 10 min). Isso evita reagir a divergências passageiras.
   - Limitação: as 9 chamadas não acontecem no mesmo instante.
2. **Identidade** (na reconciliação, um passe completo pela lista, cerca de 62 requisições):
   - conjunto de códigos do portal versus o da base;
   - **faltando na base** (inserida na hora e colocada na fila);
   - **faltando no portal** (vira suspeita de ausência, ver 6.6);
   - **repetidas no passe** (efeito esperado da paginação, só contadas).
   - Só é considerada **completa** se todas as páginas tiverem sucesso. Uma reconciliação incompleta não marca ausências e fica registrada como incompleta.
   - Cada página tem até **3 tentativas** (além das 4 do cliente HTTP): com o portal falhando de propósito, perder um passe de ~62 páginas por causa de uma página desperdiçaria o orçamento.
3. **Conteúdo:**
   - **Campos principais:** no mesmo passe da reconciliação, compara o `versao_hash` recebido com o gravado. As divergências são contadas e corrigidas pelas regras da seção 5. **Não custa nenhuma requisição a mais.**
   - **Históricos:** uma **auditoria rotativa** busca 1 detalhe a cada 30 s quando a fila está vazia, sempre a entrega com o `historico_verificado_em` mais antigo, e compara o `historico_hash`. O orçamento é de cerca de 2 requisições por minuto, o que cobre a base inteira em cerca de 1 dia. **Isso não é uma prova completa:** a tela mostra a cobertura ("X de Y históricos conferidos com o portal nas últimas 24 h").

Limitação documentada: sem um *snapshot* consistente na API, **não existe igualdade global garantida num instante**. O que oferecemos é convergência mais verificação contínua com escopo declarado.

### 6.6 Ausência (conservadora e baseada em evidência)
| Evidência | Estado |
|---|---|
| Entrega da base não vista num passe de identidade **completo** | `suspeita_ausencia_em = agora` e tarefa na fila (prioridade 1) para buscar o detalhe |
| Entrega **já suspeita** e o detalhe responde **404 no formato de erro da API** (`{erro, mensagem}`; 404 em HTML ou outro JSON, como o de uma rota inexistente, não serve) | `ausente_desde = agora` (**ausência confirmada**). A entrega **nunca é apagada**. |
| 404 sem suspeita prévia | Só adia a tarefa: um 404 isolado pode ser momentâneo |
| O `total` da lista cai para menos da metade das entregas presentes na base | Resposta tratada como inválida: a página é pedida de novo e, se persistir, a reconciliação fica **incompleta** e não marca nada. Um único "portal vazio" não vira milhares de suspeitas |
| O detalhe responde 200 | Limpa a suspeita (era só um efeito da paginação) e atualiza |
| Entrega reaparece numa lista ou num detalhe | Limpa `suspeita_ausencia_em` e `ausente_desde` |
| Reconciliação incompleta, falha do portal ou conta encerrada | **Nenhuma** marcação de ausência |

Na tela, entregas ausentes aparecem com uma marca e ficam fora da contagem de comparação.

### 6.7 Sessão
- O token é renovado **antes de expirar** (quando faltam 30 s ou menos para o `expira_em`) e também ao receber 401 `token_expirado`. A requisição original é repetida **uma única vez**.
- Se a renovação falhar, faz login de novo.
- Login com 401 ou 403 por credenciais: **erro que exige intervenção humana**. A situação passa a `credenciais_invalidas` e novas tentativas acontecem **no máximo a cada 5 min**. Nunca há um laço de login.
- Logins têm um intervalo mínimo de 30 s entre si. (Uma tentativa de login que falha por rede ou 5xx ainda pode ter até 4 tentativas internas, com *backoff*.)
- **Um único cliente HTTP por processo:** reconectar ao banco não recria o cliente, então o intervalo de login, o *circuit breaker* e o ritmo continuam valendo.
- **Identificação do cliente:** `X-RC-Client` vai com o valor do frontend (`portal-web/3.4.1`), que o portal exige; a nossa identificação honesta vai no `User-Agent` (`rotacerta-coletor/1.0`). Se o portal responder `400 cliente_nao_suportado` (nova versão do frontend), o coletor relê o JavaScript público do portal, extrai o novo identificador e tenta de novo, no máximo uma vez a cada 10 min.
- O token, os cookies e a senha **nunca vão para os logs**.

### 6.8 Ritmo, tentativas e *circuit breaker* (uma única hierarquia)
1. **Ritmo preventivo** (antes de cada requisição):
   - intervalo mínimo de 250 ms entre requisições;
   - se o último `X-RateLimit-Remaining` for 2 ou menos, espera `X-RateLimit-Reset` **+ 0,5 s**. A folga existe porque o `Reset` vem arredondado em segundos inteiros: esperar o valor exato num balde de fichas gerava 429 (medido no portal falso: 76 em 278 requisições; com a folga, zero).
   - Interpretação do `Reset`: um valor acima de 10⁹ é tratado como horário Unix; caso contrário, como segundos. Em ambos os casos o valor fica limitado a 60 s. A semântica é **observada, não confirmada**: o limite de 60 s protege contra uma interpretação errada.
2. **Tentativas de uma requisição** (no máximo 4):
   - 429: espera `Retry-After` (em segundos **ou** em data HTTP), senão o `Reset`, senão o *backoff*; tudo limitado a 120 s.
   - Timeout, erro de conexão, 5xx, 503 em HTML ou resposta inválida: *backoff* exponencial com *jitter* (`min(60, 1 × 2^n) × aleatório(0,5…1,0)`).
   - 4xx que não seja 401, 404 ou 429: **erro permanente, sem nova tentativa.**
3. ***Circuit breaker*** (entre operações): se uma requisição falha depois de esgotar as tentativas, `falhas_seguidas` aumenta.
   - Com **5 falhas seguidas**, o circuito abre: nenhuma requisição durante um tempo de espera que começa em 15 s e dobra até **5 min** (o ritmo conservador numa queda prolongada).
   - Depois disso, o circuito fica meio aberto: a **próxima** requisição de dados vai **uma única vez**, sem tentativas extras. Se der certo, fecha; se falhar, reabre com o dobro da espera.
   - Só respostas de **dados** fecham o circuito. Um login ou uma renovação bem-sucedidos não contam (antes contavam, e isso mantinha o circuito sempre fechado numa queda da API de dados: 651 requisições em 1 hora simulada).
   - Ao fechar, o ritmo preventivo continua valendo, então **não existe rajada** de requisições depois da recuperação.
   - O *backoff* atua **dentro** de uma requisição; o *circuit breaker*, **entre** requisições. Os dois não competem.
4. **Classes de erro:**
   - `ErroTemporario` (tentar de novo);
   - `ErroPermanente` (não tentar; registrar);
   - `ErroIntervencao` (credenciais inválidas, identificador de cliente recusado sem solução: mostrar o estado e tentar de novo só a cada 5 min).
   - `Interrompido` (parada pedida durante uma espera: a operação é abandonada antes de enviar a requisição; não conta como falha do portal).

### 6.9 Estado da conta
- `liberado: false`: aguarda (`conta_nao_liberada`) consultando a cada 30 s.
- `encerrado: true`: para de coletar (`acesso_encerrado`) e a tela continua servindo a base. A conta é conferida só a cada 10 min (o acesso poderia ser reaberto), sem manter uma sessão viva.

### 6.10 Interrupções e transações
- Nenhuma transação fica aberta durante uma requisição HTTP ou uma espera.
- Unidades atômicas:
  - página da lista com o checkpoint;
  - detalhe completo (entrega, histórico e fila);
  - ciclo incremental com a marca d'água (a marca vai num commit separado, **depois** das páginas, cujos upserts são idempotentes);
  - fim da reconciliação com as marcações de suspeita.
- Interromper o processo **antes** do commit desfaz a transação, e o trabalho é refeito ao reiniciar (é idempotente). Interromper **depois** do commit: o progresso já está salvo.
- Em ambos os casos não há perda, duplicidade, histórico pela metade nem avanço indevido.
- Com o Postgres fora do ar, o coletor espera com *backoff* e reconecta. A web responde 503 com uma página amigável.
- SIGTERM: termina a unidade atômica em andamento e sai. Uma espera longa (429, limite, login) é **interrompida** antes de enviar a requisição, e o incremental e a reconciliação checam a parada entre páginas, então a saída cabe nos 20 s que o Docker concede.

## 7. Validação (Pydantic)

- Modelos `EntregaResumo` (lista), `EntregaDetalhe` (resumo + `ocorrencias: list[Ocorrencia]`, **obrigatório**), `PaginaEntregas` e `Ocorrencia`. Todos com `extra="allow"`, para que campos novos sejam preservados nos dados brutos.
- Os campos obrigatórios conforme o manual devem existir, mas podem ser nulos onde isso é legítimo (`entregue_em`, `previsao_entrega` e, por segurança, os opcionais).
- `status`: texto livre, para que um status novo não quebre nada.
- Valores monetários e peso em `Decimal`, maiores ou iguais a zero. `volumes` inteiro maior ou igual a zero. Horários **com fuso** obrigatório.
- No detalhe, o `codigo_rastreio` precisa ser igual ao solicitado; se não for, a resposta é inválida.
- Página:
  - item inválido: os itens válidos são processados normalmente (é seguro, por causa das versões) e o código do inválido, se puder ser lido, vai para a fila, para que o detalhe tente de novo;
  - estrutura inválida, HTML ou JSON quebrado: a página inteira falha e o progresso não avança;
  - `itens = []` com `pagina <= total_paginas` e `total > 0`: considerada inconsistente, falha temporária.

## 8. Observabilidade e tela

**Quatro dimensões, mostradas separadamente:**
1. **Aplicação local:** a web responde e o banco responde.
2. **Coletor:** heartbeat recente (menos de 60 s). Se o heartbeat estiver velho, a situação é **"Coletor indisponível"**, mesmo que o último estado gravado dissesse "ok".
3. **Portal:** ok, limitando, em manutenção, indisponível, conta não liberada, acesso encerrado ou credenciais inválidas.
4. **Dados:**
   - **atualidade:** idade do último incremental concluído (acima de 3 min vira "dados desatualizados");
   - **completude:** fase, progresso da carga, históricos pendentes, idade da tarefa mais antiga e os três níveis de verificação.

A situação geral é derivada dessas dimensões: Inicializando / Sincronizando (carga) / Operacional / Dados desatualizados / Históricos pendentes / Portal limitando requisições / Portal em manutenção / Portal indisponível / Coletor indisponível / Recuperando / Acesso encerrado.

Também exibimos: última resposta OK **e** último ciclo concluído (separados), requisições, 429, falhas seguidas, estado do circuito, latência média, tempo estimado para terminar a carga (pelo ritmo observado) e os últimos eventos.

**Páginas:**
- `/`: lista com filtro por status, busca e paginação.
  - Filtros e paginação ficam na URL, então a atualização automática não perde nada.
  - A atualização a cada 15 s troca **só** a tabela e a faixa de saúde via `fetch`, mantendo a rolagem.
  - Pausa enquanto o campo de busca está em foco.
- `/entregas/{codigo}`: todos os campos e uma linha do tempo das ocorrências. A página não se atualiza sozinha; ela mostra um aviso "há dados novos" com um link.
- `/saude`: painel completo.
- A tela é **somente leitura**, sem botões que acionem o coletor. Isso é deliberado: menos superfície, e nada de comunicação entre a web e o coletor.
- O visual é sóbrio, em estilo operacional (tabela densa, tipografia legível, cores só para status e situação), responsivo, com estados vazios, de erro e de "carregando". Status desconhecidos aparecem crus.
- **Nada de indicadores de negócio** que o manual não pede.

## 9. Garantias e limitações (o que podemos afirmar)

**Garantido pelas transações e constraints:**
- uma linha por código (PK);
- uma ocorrência por `(código, seq)`;
- histórico nunca gravado pela metade;
- versão nunca regride;
- progresso nunca avança sem a gravação correspondente;
- nada é apagado automaticamente;
- a fila sobrevive a reinícios.

**Depende do portal:**
- completude num passe (sem cursor ou *snapshot*), compensada pela reconciliação;
- detecção de mudanças por `atualizado_em`, compensada pela comparação de hash e de `ultima_ocorrencia` e pela auditoria rotativa;
- ausência confirmada só se o 404 for sinal de remoção (hipótese).

**Prazo de convergência esperado:**
- mudança comum: até cerca de 1 minuto;
- entrega **nova** que chegue malformada numa página do incremental (ignorada como item inválido): até a próxima reconciliação (30 min);
- qualquer divergência detectável pela lista: até a próxima reconciliação (30 min);
- divergência só no histórico, sem mudança de `atualizado_em`: até a auditoria rotativa alcançar aquela entrega.

## 10. Orçamento e desempenho
- Primeira carga: cerca de 62 páginas de lista e cerca de 3051 detalhes, mais sessão e verificações, ou seja, aproximadamente **3150 requisições**.
- A estimativa inicial (janela de ~10 s, 13 a 15 min) foi **corrigida pela sonda**: o limite sustentado é de ~40 req/min, então a primeira carga leva **de 60 a 80 min**. A tela continua funcional durante a carga, com progresso e ETA.
- **Medido na carga real (08/12):** 1h53, 4.548 requisições (~39,5/min), 0 respostas 429. Ela passou de 30 min, mas a concorrência continua descartada: o ritmo já estava no teto do limite, então paralelizar não encurtaria a carga, só geraria 429. O tempo a mais em relação à estimativa vem do acompanhamento e das verificações, que dividem o mesmo orçamento durante a carga.
- Medições feitas pelo próprio coletor e exibidas no painel: latência média, taxa efetiva, fila e ETA.
- **Começamos sequenciais.** Só cogitamos concorrência se a carga real passar de 30 min. Ainda assim ela não aumentaria o limite, que é do portal: o ganho só vem quando a latência, e não o limite, for o gargalo.

## 11. Segurança
- Credenciais só no `.env`, que fica fora do Git. Existe um `.env.example` sem valores. O `.env` é preenchido pelo Rafael com o script `configurar-env.ps1`, que pede a senha sem mostrá-la.
- Logs sem token, cookie ou senha: o código nunca imprime cabeçalhos nem corpos de autenticação, e o logger do `httpx` fica em `WARNING` (não loga URLs nem cabeçalhos). Um teste confere que o token não vaza nos eventos.
- SQL sempre parametrizado. Jinja com escape automático.
- Postgres sem porta publicada. A web publicada só em `127.0.0.1:8000`. Papel do banco só leitura para a web.
- Versões das dependências fixadas (`requirements.txt` com `==`).
- Nenhuma resposta real do portal no repositório: fixtures e portal falso **só com dados sintéticos**, e `docs/NOTAS-PORTAL.md` só com a estrutura, sem dados.
- Verificação do histórico do Git antes de cada envio (procurando segredos).

## 12. Prioridades (P0 a P3)

| Prioridade | Itens |
|---|---|
| **P0** (exigido pelo manual) | Compose subindo do zero; esquema; sessão com renovação; carga inicial completa com histórico; upsert sem duplicar; incremental; lista com filtro por status e paginação; detalhe com histórico; README; `.env` |
| **P1** (confiabilidade) | Regras de versão; fila persistente com proteção contra *starvation*; checkpoints; ritmo preventivo, 429 e *backoff*; *circuit breaker*; validação; heartbeat; reconciliação de identidade; ausência conservadora; testes de falha no portal falso; `USO-DA-IA.md` |
| **P2** (diferencial) | Painel de saúde completo; verificação de contagem; verificação de conteúdo na reconciliação; auditoria rotativa; ETA e métricas; busca |
| **P3** (opcional) | Registro de mudanças por entrega; testes visuais em vários tamanhos de tela; `mypy` |

## 13. Ordem de implementação (com o prazo)

| Etapa | Conteúdo | Limite |
|---|---|---|
| 1. Fundação | Estrutura, Compose, Postgres e papéis, esquema, configuração, healthchecks, portal falso mínimo | hoje à noite |
| 2. Comunicação | `PortalClient` (sessão, ritmo, tentativas, *circuit breaker*, validação) e testes de falha | hoje à noite |
| 3. Coleta | Carga inicial, fila, regras de versão, transações e testes de interrupção | hoje à noite |
| 4. **Validação real** | Sonda conservadora (medir a janela e a latência, confirmar os contratos) e **primeira carga completa real** | **assim que o `.env` existir, no máximo 08/12 às 12h** |
| 5. Sincronização contínua | Incremental, marca d'água, reconciliação, ausência | noite / manhã |
| 6. Tela P0 | Lista, filtros, paginação, detalhe, atualidade | noite / manhã |
| 7. Diferencial | Painel de saúde, verificações, auditoria | manhã de 08/12 |
| 8. Entrega | README, `USO-DA-IA.md`, auditoria final, segurança, ensaio | antes das 18h (a parte real); o repositório até as 22h |

---

## Apêndice A: matriz de rastreabilidade (manual → funcionalidade → teste)

Os nomes abaixo são os dos testes que existem em `tests/` (conferidos com `grep` em 08/12).

| Requisito do manual | Funcionalidade | Teste |
|---|---|---|
| Guardar todas as entregas (existentes, novas, finalizadas) | Carga inicial sem filtro de status, incremental e reconciliação | `test_carga_inicial_base_vazia`, `test_entrega_nova_durante_a_carga_e_capturada`, `test_incremental_pega_novas_e_alteradas` |
| Cada entrega uma vez só, no estado mais recente | PK, upsert e regras de versão | `test_carga_repetida_nao_duplica`, `test_resposta_antiga_nao_regride`, `test_mesmo_horario_conteudo_diferente_vira_conflito_e_vai_para_fila`, `test_lista_nao_apaga_campos_que_so_existem_no_detalhe` |
| Histórico completo | Fila e substituição transacional | `test_historico_substituido_de_forma_atomica`, `test_historico_vazio_e_legitimo`, `test_historico_ausente_nao_apaga_o_gravado`, `test_detalhe_antigo_nao_substitui_historico`, `test_ocorrencia_corrigida_sem_mudar_horario_e_achada_pela_auditoria` |
| Status como o portal informa | `status TEXT` cru e rótulo só na tela | `test_campo_novo_e_status_desconhecido_sao_preservados`, `test_status_desconhecido_aparece_cru` |
| Não quebrar com informações novas | `extra="allow"` e `dados_brutos` | `test_campo_novo_e_status_desconhecido_sao_preservados`, `test_item_invalido_nao_derruba_a_pagina` |
| Lista com filtro por status e paginação (busca é bônus) | `/` | `test_lista_filtro_e_paginacao_combinados`, `test_busca_por_codigo_e_nota_fiscal`, `test_fragmentos_para_atualizacao_automatica` |
| Detalhe com informações e histórico | `/entregas/{codigo}` | `test_detalhe_mostra_campos_e_historico`, `test_detalhe_inexistente_e_404_amigavel` |
| Atualização em tempo próximo ao real | Incremental a cada 30 s com fila prioritária | `test_incremental_pega_novas_e_alteradas`, `test_incremental_usa_sobreposicao`, `test_fila_sem_starvation`, `test_sobe_vazio_enche_e_acompanha` |
| Sessão e expiração | §6.7 | `test_token_expirado_no_portal_renova_e_repete`, `test_token_renovado_antes_de_expirar_sem_novo_login`, `test_renovacao_recusada_faz_login_de_novo`, `test_credenciais_invalidas_pede_intervencao_e_nao_martela` |
| Identificação exigida pelo portal | `X-RC-Client` e redescoberta | `test_portal_exige_cliente_conhecido_e_redescobre_quando_muda`, `test_cliente_nao_suportado_sem_solucao_pede_intervencao` |
| Limitar requisições, instável, lento, fora do ar | §6.8 | `test_429_com_retry_after_espera_e_tenta_de_novo`, `test_429_sem_retry_after_usa_reset`, `test_falhas_temporarias_sao_repetidas` (500, 503 HTML, JSON inválido, HTML com 200, 404 HTML), `test_falhas_de_rede_sao_repetidas` (timeout, conexão), `test_manutencao_aparece_na_situacao`, `test_circuito_abre_nao_insiste_e_recupera`, `test_queda_longa_do_portal_e_recuperacao_sem_rajada` |
| Não perder dados | Transações e validação | `test_interrupcao_antes_do_commit_desfaz_a_pagina`, `test_reinicio_no_meio_da_carga_retoma_sem_perder`, `test_fila_sobrevive_a_reinicio`, `test_pagina_vazia_inesperada_nao_avanca`, `test_marca_dagua_nao_avanca_se_uma_pagina_falhar` |
| Ser um bom cliente | Ritmo preventivo e orçamento | `test_ritmo_preventivo_evita_429`, `test_ritmo_sem_429_com_limite_em_balde` |
| "Base = portal" | Verificação em 3 níveis | `test_verificacao_de_contagem_detecta_divergencia`, `test_contagens_iguais_com_codigos_diferentes_sao_detectadas`, `test_conteudo_divergente_com_contagens_iguais_e_corrigido` |
| Ausência sem apagar | §6.6 | `test_entrega_removida_vira_suspeita_depois_ausente_sem_apagar`, `test_reconciliacao_incompleta_nao_marca_ausencia`, `test_ausente_que_reaparece_volta_a_ser_presente` |
| Saúde honesta | Heartbeat e 4 dimensões | `test_coletor_parado_nao_aparece_como_saudavel`, `test_historicos_pendentes_nao_e_operacional`, `test_portal_fora_mas_dados_locais_disponiveis` |
| Segurança da tela | Escape e papel só leitura | `test_conteudo_do_portal_e_escapado`, `test_web_nao_consegue_escrever`, `test_banco_fora_mostra_erro_amigavel` |
| Subir do zero (Docker Compose) | Compose e init do banco | `test_sobe_vazio_enche_e_acompanha` e ensaio manual registrado no README |
| Credenciais fora do código | `.env` | revisão com `git log -p` e `git grep` antes do envio |
| Logs visíveis | stdout e painel | `test_cabecalhos_identificam_a_aplicacao_e_nao_vazam_token` e demonstração |
| README | `README.md` | revisão final |
| Achados da auditoria independente | Fila não trava, savepoint por item, heartbeat nas esperas, parada, reconciliação resiliente, ausência em dois passos, cliente único | `test_detalhe_com_erro_temporario_nao_trava_a_fila`, `test_detalhe_que_o_banco_recusa_nao_trava_a_fila`, `test_item_que_o_banco_recusa_nao_trava_a_carga`, `test_total_zerado_numa_resposta_nao_gera_suspeitas`, `test_queda_persistente_do_total_nao_marca_ausencias`, `test_reconciliacao_repete_a_pagina_que_falhou`, `test_404_sem_suspeita_nao_marca_ausente`, `test_404_json_fora_do_formato_do_portal_nao_e_prova`, `test_codigo_vai_codificado_na_url`, `test_extras_aninhados_nao_mudam_o_hash`, `test_conflito_de_mesma_versao_e_prioritario_e_registrado`, `test_heartbeat_continua_durante_espera_do_portal`, `test_parada_interrompe_espera_do_portal`, `test_reconciliacao_que_falha_nao_repete_sem_pausa`, `test_falha_persistente_na_carga_espaca_as_tentativas`, `test_acesso_encerrado_consulta_o_portal_raramente` |

## Apêndice B: matriz de riscos

| Risco | Impacto | Probabilidade | Mitigação | Prioridade |
|---|---|---|---|---|
| Primeira carga real não acontecer antes das 18h | Muito alto | Média | Etapa 4 antecipada; `.env` criado hoje; carga retomável | P0 |
| Janela do limite maior que a esperada (carga lenta) | Alto | Média | Medir na sonda; ETA no painel; a carga continua em segundo plano enquanto a tela já funciona | P1 |
| Pular entrega por paginação dinâmica | Alto | Baixa/Média | Ordens escolhidas (`-criado_em` e `-atualizado_em`) e reconciliação de identidade | P1 |
| Resposta antiga sobrescrever dado novo | Alto | Baixa | Regras de versão e testes | P1 |
| Histórico desatualizado sem mudança de `atualizado_em` | Médio | Baixa | `ultima_ocorrencia` e auditoria rotativa | P2 |
| Rajadas de 429 observadas pelos avaliadores | Alto (reputação) | Média | Ritmo preventivo; uma thread; *circuit breaker* | P1 |
| Laço de login, bloqueio da conta | Alto | Baixa | Intervalo mínimo de 30 s e estado de intervenção humana | P1 |
| Painel indicando falsamente "saudável" | Médio | Média | Heartbeat e dimensões separadas | P2 |
| Vazamento de credenciais ou dados reais no Git | Muito alto | Baixa | `.gitignore`, só dados sintéticos, `git grep` antes de enviar | P0 |
| Portal real fora do ar na hora da demonstração | Alto | Baixa | Plano B com o portal falso; a tela continua servindo a base | P2 |
| Rafael não conseguir explicar alguma parte | Muito alto | Média | Explicação didática por etapa; código simples; perguntas de treino | P0 |
| Tempo insuficiente | Alto | Média | Corte por P3 → P2; nunca cortar P0 ou P1 | P0 |
| Postgres reiniciar ou cair | Médio | Baixa | Volume; reconexão com *backoff*; web com 503 amigável | P1 |

## Apêndice C: o que mudou em relação à versão 1, e por quê

| Mudança | Por quê |
|---|---|
| Incremental passa a usar `-atualizado_em` (decrescente) | Na ordem crescente, uma atualização durante a paginação podia **pular** uma entrega. |
| A versão passa a ser o par `(atualizado_em, hash)`, com uma política para o empate | O mesmo horário não garante o mesmo conteúdo. |
| Fila em tabela própria, com tentativas, *backoff* e prioridade metade/metade | Evita *starvation* e evita que uma entrega problemática trave as demais. |
| Ausência em dois passos (suspeita, depois 404) | Uma paginação dinâmica não serve de prova de remoção. |
| Verificação em três níveis com escopo declarado | Contagens iguais não provam igualdade. |
| Heartbeat e quatro dimensões de saúde | Um coletor morto não pode parecer saudável. |
| Dois papéis no banco; web só leitura; porta só local | Menor privilégio. |
| Dados brutos sem as `ocorrencias`; a lista não toca no histórico | Evita que o resumo sobrescreva dados do detalhe. |
| `Retry-After` em segundos **e** em data; `Reset` com limite | A semântica não está confirmada. |
| `X-RC-Client` com o valor do frontend e redescoberta automática | A sonda mostrou que o portal recusa qualquer outro valor. |
| Espera `Reset + 0,5 s` na margem do limite | O limite real é um balde de fichas com `Reset` arredondado. |
| Só respostas de dados fecham o *circuit breaker*; meio-aberto com tentativa única | Teste de queda longa mostrou que renovações mantinham o circuito fechado. |
| Datas HTTP sem fuso assumidas como UTC | Um cabeçalho `Date` duplicado chegava sem fuso e derrubava o coletor (`TypeError`). |

**Deixado de fora deliberadamente:**
- **Concorrência:** sem medição que a justifique.
- **Botão "sincronizar agora" na tela:** exigiria um canal entre a web e o coletor, e o coletor já sincroniza a cada 30 s.
- **mypy:** custo de tempo.
- **Atualização ao vivo com SSE:** o `fetch` periódico basta.
- **Comparação total dos históricos a cada verificação:** exigiria cerca de 3000 requisições por verificação, o que é irresponsável com o portal.
- **Registro de mudanças por entrega:** P3, só se sobrar tempo.

**Discordância com a revisão:** a sugestão de marcar a ausência só depois de "uma verificação posterior" de lista foi trocada pela **confirmação via 404 do detalhe**. É uma evidência direta, custa 1 requisição por suspeita em vez de outro passe de 62, e é mais simples de explicar.

## Apêndice D: bloqueadores antes de implementar

1. **`.env` com as credenciais:** só o Rafael pode criar, com o `configurar-env.ps1`. Bloqueia apenas a etapa 4 (portal real). Todo o resto avança com o portal falso.
2. **Repositório no GitHub:** criado como **privado** (`rotacerta-integracao`). O manual pede que, se for privado, se dê acesso de leitura ao usuário que eles informarem. Isso é com o Rafael, no momento do envio.
3. **Nenhum outro bloqueador técnico:** Docker, Python, Git e o `gh` estão disponíveis e autenticados.
