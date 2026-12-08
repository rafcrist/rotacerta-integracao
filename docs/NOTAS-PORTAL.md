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
- Toda resposta traz `X-RateLimit-Limit: 40`, `X-RateLimit-Remaining` e `X-RateLimit-Reset` (segundos até a janela reiniciar).
- Quando o limite estoura, a API responde `429` e o portal mostra "Muitas consultas em sequência". Ainda falta confirmar se ela envia `Retry-After`.

## Falhas conhecidas pelo próprio portal
- `503` com `content-type: text/html` = "Portal em manutenção". O corpo não é JSON, então é preciso tratar antes de tentar ler o JSON.

## Consequências para a solução
- A primeira carga leva cerca de 62 requisições de lista e cerca de 3051 de detalhe. Respeitando o limite de 40 por janela, isso dá uns 10 a 15 minutos. É preciso **mostrar o progresso** e **retomar de onde parou**.
- No acompanhamento, consultar `atualizado_desde = (última atualização vista − margem de segurança)` e buscar o detalhe só das entregas que voltarem nessa consulta.
- Ordenar a primeira carga por `-criado_em` (estável): entregas novas entram no topo, o que só gera repetições, nunca buracos. O upsert resolve as repetições.
- Renovar o token antes de expirar ou ao receber `401 token_expirado`. Se a renovação falhar, fazer login de novo com as credenciais do `.env`.
