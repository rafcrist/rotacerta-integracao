# Anotações: como o portal da RotaCerta funciona

Investigação feita em 07/12/2026 com o navegador: aba de rede das ferramentas de desenvolvedor e leitura do JavaScript do próprio portal (`/assets/index-*.js`). Foram feitas poucas requisições manuais.

## Visão geral
- O portal é uma aplicação React (SPA). Todos os dados vêm de uma **API JSON interna** com base em `/api/_`.
- Todas as chamadas enviam os cabeçalhos `X-RC-Client: portal-web/3.4.1` e `Accept: application/json`.
- `GET /api/_/conta/estado` informa a empresa da conta, `liberado`, `encerrado` e `fim_em`. A API já devolve apenas as entregas da empresa logada.

## Autenticação
| Ação | Requisição | Resposta |
|---|---|---|
| Login | `POST /api/_/auth/sessao` com corpo `{"login": "...", "senha": "..."}` | `{access_token, expira_em, liberado}` e um cookie de renovação (enviado com `credentials: include`) |
| Renovar | `POST /api/_/auth/renovar` (usa só o cookie) | `{access_token}` novo |
| Sair | `POST /api/_/auth/sair` | |

- O `access_token` é um JWT enviado como `Authorization: Bearer ...`. **Ele dura só cerca de 3 minutos** (diferença entre `iat` e `exp`).
- Quando o token expira, a API responde `401` com corpo `{"erro": "token_expirado", ...}`. O portal chama `/auth/renovar` uma vez e repete a requisição. Se a renovação falhar, volta para o login.
- Os erros seguem o formato `{"erro": "<codigo>", "mensagem": "<texto>"}`.

## Entregas
### Lista: `GET /api/_/v2/entregas`
Parâmetros encontrados no JavaScript do portal:
- `pagina`, `por_pagina` (**máximo de 50**: pedir 500 devolve 50)
- `status`: `aguardando_coleta`, `coletada`, `em_transferencia`, `em_rota_entrega`, `entregue`, `ocorrencia`, `devolvida`, `cancelada`
- `busca`, `uf_destino`
- **`atualizado_desde`** (data e hora ISO-8601): devolve só o que foi atualizado a partir daquele momento. **É o filtro para a sincronização incremental.**
- `ordenar`: `-criado_em` (padrão), `-atualizado_em`, `atualizado_em`

Resposta: `{itens: [...], pagina, por_pagina, total, total_paginas}`. Em 07/12 às 21h37 o `total` era **3051** (62 páginas de 50).

Cada item da lista traz: `codigo_rastreio`, `nota_fiscal`, `pedido_cliente`, `destinatario{nome,cidade,uf}`, `origem{cidade,uf}`, `peso_kg`, `volumes`, `valor_mercadoria`, `valor_frete`, `status`, `previsao_entrega`, `entregue_em`, `criado_em`, `atualizado_em`, `ultima_ocorrencia{...}` e `canal_venda` (campo que não aparece no manual, sinal de que o portal pode ganhar campos novos).

### Detalhe: `GET /api/_/v2/entregas/{codigo}`
Traz os mesmos campos da lista e mais **`ocorrencias`**: o histórico completo, em ordem cronológica, cada uma com `{tipo, descricao, local, ocorrido_em}`.
- **O histórico só existe no detalhe**: é uma requisição por entrega.

## Limite de requisições
- Toda resposta de dados traz `X-RateLimit-Limit: 40`, `X-RateLimit-Remaining` e `X-RateLimit-Reset` (segundos inteiros; pela sonda, o comportamento é de balde de fichas, ver abaixo).
- Quando o limite estoura, a API responde `429` e o portal mostra "Muitas consultas em sequência". Ainda falta confirmar se ela envia `Retry-After`.

## Falhas conhecidas pelo próprio portal
- `503` com `content-type: text/html` = "Portal em manutenção". O corpo não é JSON, então é preciso tratar antes de tentar ler o JSON.

## Consequências para a solução
- A primeira carga leva cerca de 62 requisições de lista e cerca de 3051 de detalhe. Com o limite medido na sonda (~40 requisições por minuto sustentadas), isso dá **de 60 a 80 minutos** (estimativa inicial de 10 a 15 min, corrigida pela sonda abaixo). É preciso **mostrar o progresso** e **retomar de onde parou**.
- No acompanhamento, consultar `atualizado_desde = (última atualização vista − margem de segurança)` e buscar o detalhe só das entregas que voltarem nessa consulta.
- Ordenar a primeira carga por `-criado_em` (estável): entregas novas entram no topo, o que só gera repetições, nunca buracos. O upsert resolve as repetições.
- Renovar o token antes de expirar ou ao receber `401 token_expirado`. Se a renovação falhar, fazer login de novo com as credenciais do `.env`.

## Sonda conservadora (08/12/2026, por volta da 0h; cerca de 20 requisições espaçadas)
Feita pelo navegador, com a sessão já logada, sem provocar falhas nem 429.

| Pergunta | Resultado |
|---|---|
| `X-RC-Client` é exigido? | **Sim.** Sem o cabeçalho, ou com um valor próprio (`rotacerta-coletor/1.0`), a API responde `400 {"erro":"cliente_nao_suportado"}`. Só o identificador do frontend (`portal-web/3.4.1`, que aparece no JavaScript público) é aceito. Essa resposta não traz cabeçalhos de limite. |
| Como é o limite? | Com requisições a cada ~1,5 s, o `X-RateLimit-Remaining` ficou **sempre em 39** e o `Reset` em 2. Antes, numa sequência rápida, apareceram `Remaining` 39 → 38 → 36 com `Reset` 2 → 3 → 6. O comportamento é de **balde de fichas** (40 fichas, reposição de ~1 a cada 1,5 s), ou seja, **~40 requisições/min sustentadas**. (Inferência por observação, não confirmada.) |
| Renovação conta no limite? | A resposta de `/auth/renovar` **não** traz cabeçalhos `X-RateLimit-*`. |
| Instabilidade | **2 de 6** requisições comuns deram **HTTP 500** sem motivo aparente: o portal falha de propósito. |
| `atualizado_desde` | Aceita `2026-12-08T02:03:50.000Z` e `2026-12-07T23:03:50-03:00` (mesmo resultado). **Inclui** o próprio instante (`>=`). |
| `ultima_ocorrencia.ocorrido_em` = `atualizado_em`? | Sim, em **50 de 50** entregas conferidas. |
| Cabeçalho `Date` | Presente em todas as respostas (usado como relógio do portal). |

**Consequência:** a primeira carga (cerca de 3100 requisições) leva **de 60 a 80 minutos** em ritmo responsável. A concorrência não ajudaria, porque o gargalo é o limite do portal e não a latência. *(Medido depois, na carga real: 1h53 no total, com ~0,8 s de latência média e ~39,5 req/min, ou seja, no teto do limite.)*
