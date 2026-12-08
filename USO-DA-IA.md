# Como a IA foi usada neste projeto

Registro honesto, escrito durante o trabalho (e não reconstruído no fim). Ferramenta: Claude (Claude Code), conduzido por mim.

## Divisão de papéis
- **Decisões minhas:**
  - a escolha da tecnologia (a mesma da equipe: Python/FastAPI/PostgreSQL), entre as alternativas que a IA apresentou;
  - os extras (verificação "base = portal" e painel de saúde);
  - a regra de testar os casos difíceis em cada etapa e investigar falhas antes de corrigir;
  - a revisão crítica que exigiu versionamento, fila sem *starvation*, ausência conservadora e verificação em 3 níveis;
  - o uso de commits por funcionalidade.
- **Feito pela IA, sob minha condução:**
  - a investigação do portal no navegador (rede e código JavaScript do portal, poucas requisições);
  - o rascunho da arquitetura;
  - o código e os testes.
- **Login no portal:** a IA não digitou minha senha em lugar nenhum. Eu fiz login no navegador e criei o `.env` com um script que lê a senha sem exibi-la.

## Hipóteses que precisaram ser corrigidas
1. **Incremental em ordem crescente de `atualizado_em`.**
   - O primeiro desenho da IA paginava o incremental do mais antigo para o mais novo.
   - Na revisão, percebemos que uma entrega atualizada no meio da paginação vai para o fim e desloca as outras para trás, o que pode **pular** uma entrega.
   - Trocado para a ordem decrescente, em que o pior caso é repetir. Ver `docs/ARQUITETURA.md`, apêndice C.
2. **"Base = portal" por contagem.**
   - A verificação proposta inicialmente comparava só as contagens.
   - Duas bases com as mesmas contagens podem ter registros diferentes.
   - Virou uma verificação em 3 níveis (contagem, identidade, conteúdo). Existe um teste que prova o caso: `test_contagens_iguais_com_codigos_diferentes_sao_detectadas`.
3. **Ausência por não aparecer na lista.**
   - Uma paginação dinâmica não prova remoção.
   - Agora a ausência só é confirmada por um 404 do detalhe, e a entrega nunca é apagada.

## Erros encontrados nos testes (e como foram validados)
1. **O *circuit breaker* nunca ficava aberto numa queda longa.**
   - *Como apareceu:* o teste de ponta a ponta `test_queda_longa_do_portal_e_recuperacao_sem_rajada` simula 1 hora com a API de dados fora e mede as requisições. Ele falhou com **651 requisições**; o esperado era menos de 120.
   - *Causa raiz:* o login e a renovação continuavam funcionando, e cada renovação bem-sucedida chamava `_sucesso()`, que zerava as falhas e fechava o circuito. Além disso, a requisição de teste do estado meio-aberto fazia até 4 tentativas.
   - *Correção:* só uma resposta de dados fecha o circuito, e o teste do meio-aberto é uma requisição única.
   - *Validação:* o teste de ponta a ponta passou e foi criado o teste de regressão `test_renovacao_ok_nao_fecha_circuito_se_dados_continuam_fora`.
2. **Um teste que não testava o que dizia.**
   - `test_marca_dagua_nao_avanca_se_uma_pagina_falhar` falhou.
   - Investigando, a causa era o próprio teste: ele alterava entregas sorteadas, mas só 34 eram distintas, então o incremental tinha uma página só e a "página 2 com falha" nunca era pedida.
   - O teste foi corrigido para alterar 60 entregas distintas. O código estava certo; o teste é que dava uma falsa segurança.

3. **O coletor seria recusado pelo portal real: `X-RC-Client`.**
   - A IA tinha decidido enviar um identificador próprio, honesto (`rotacerta-coletor/1.0`), e o portal falso aceitava qualquer valor.
   - A sonda no portal real mostrou `400 cliente_nao_suportado` para qualquer valor diferente do frontend. **Todos os testes passavam, e a aplicação não funcionaria de verdade.**
   - *Lição:* o portal falso só testa o que a gente modela nele.
   - *Correção:* enviar o identificador aceito no `X-RC-Client` (mantendo a nossa identificação no `User-Agent`), e redescobrir o valor no JavaScript público do portal se ele mudar de versão.
   - O portal falso agora exige o cabeçalho, e foram criados testes para a troca de versão e para o caso sem solução.
4. **429 "evitáveis" com limite em balde.**
   - A sonda sugeriu que o limite real é um balde de fichas, e não uma janela fixa. Modelei isso no portal falso e o teste de ritmo falhou com **76 respostas 429 em 278 requisições**.
   - Instrumentei a sequência: o `Reset` vem em segundos inteiros, e o cliente esperava exatamente esse valor, ficando sempre no limite exato da reposição. Um arredondamento contrário gerava um 429 a cada três requisições.
   - *Correção:* esperar `Reset + 0,5 s` quando o `Remaining` estiver na margem. O teste passou com zero 429, nos dois significados possíveis do `Reset`.

5. **O coletor caiu na primeira execução completa em Docker (`TypeError`).**
   - Todos os testes passavam, mas ao subir a pilha com o portal falso o coletor parou com `can't compare offset-naive and offset-aware datetimes`.
   - *Causa raiz:* o uvicorn acrescenta o próprio cabeçalho `Date`, e o portal falso também enviava um. O cabeçalho duplicado chegava como `"data1, data2"`, e a leitura devolvia uma data **sem fuso**, que depois era comparada com datas com fuso. Nos testes o servidor era outro (sem o cabeçalho extra), por isso não aparecia.
   - *Correção:* `data_http` usa só a primeira data e assume UTC quando não há fuso; o portal falso sobe com `--no-date-header`; e o laço do coletor passou a registrar qualquer erro inesperado (log com traceback e evento no painel) e tentar de novo em 30 s, em vez de morrer.
   - *Validação:* teste de regressão `test_data_http_sempre_com_fuso` e nova execução completa em Docker (carga, incremental e reconciliação sem erro).
   - *Lição:* além dos testes, rodar o sistema montado do jeito que será entregue.
6. **Documentação citando testes que não existiam.**
   - A matriz de rastreabilidade da arquitetura tinha sido escrita antes do código, com nomes de testes planejados. Ao conferir com `grep`, 29 dos nomes citados não existiam (os testes existiam, com outros nomes, e alguns planejados viraram um só teste parametrizado).
   - *Correção:* a matriz foi reescrita com os nomes reais e conferida por script.

## O que aprendi
(a completar por mim, com as minhas palavras)
