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

## O que aprendi
(a completar por mim, com as minhas palavras)
