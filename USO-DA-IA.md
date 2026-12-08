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
   - A sonda sugeriu que o limite real é um balde de fichas, e não uma janela fixa. A IA modelou isso no portal falso e o teste de ritmo falhou com **76 respostas 429 em 278 requisições**.
   - A IA instrumentou a sequência: o `Reset` vem em segundos inteiros, e o cliente esperava exatamente esse valor, ficando sempre no limite exato da reposição. Um arredondamento contrário gerava um 429 a cada três requisições.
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

## Auditoria independente (um segundo agente de IA revisando o código)

A revisão crítica que eu pedi exigia uma auditoria independente antes do envio. Ela foi feita por uma instância separada da IA, sem acesso à conversa, só ao código, com a instrução de relatar apenas defeitos verificáveis, e apontou 12 achados. Para cada achado aceito, a IA **primeiro escreveu um teste que reproduzia o defeito e o viu falhar**, e só depois corrigiu. Os mais graves:

1. **Uma entrega problemática travava a fila inteira.** Um 500 ou um 404 estranho só no detalhe de uma entrega fazia a tarefa voltar sempre à frente do lote: nenhum outro histórico era buscado, e as verificações nunca rodavam. O próprio código (escrito pela IA) tinha o comentário "ErroTemporario sobe e interrompe o lote": o comportamento era intencional, mas a consequência não tinha sido percebida. *Correção:* o erro temporário adia a tarefa antes de subir.
2. **Um item que o banco recusa travava a página.** Um valor válido pelo contrato, mas fora da precisão da coluna (ex.: peso 1e15), desfazia a página inteira, e a carga ficava presa nela para sempre. *Correção:* *savepoint* por item.
3. **O painel mostraria "Coletor indisponível" com o coletor trabalhando.** O heartbeat não era gravado durante as esperas do cliente HTTP nem durante a reconciliação (~100 s). *Correção:* toda espera do cliente grava o heartbeat a cada segundo.
4. **Falhas sem pausa.** Uma reconciliação que falhava era refeita na volta seguinte: **50 reconciliações falhas em 30 min** simulados. Uma página da carga sempre inválida gerava **378 requisições em 30 min**. Com o acesso encerrado, **144 requisições por hora** só para conferir a conta. *Correção:* agendamento antes de rodar, *backoff* crescente no laço e consulta rara da conta encerrada. Os números vêm dos testes, antes e depois.
5. **Ausência confirmada fácil demais.** Qualquer 404 em JSON marcava a entrega como ausente, mesmo sem a suspeita da reconciliação, ao contrário do que a documentação prometia.
6. Menores: código sem codificação na URL, hash sensível a campos extras aninhados, cliente HTTP recriado a cada reconexão com o banco (zerando o intervalo de login e o *circuit breaker*), parada que não interrompia esperas longas, e trechos da documentação que não batiam com o código.

**Achado que não foi corrigido, só documentado:** uma entrega **nova** que chegue malformada no incremental é ignorada, e a marca d'água passa por ela. Ela só entra na base na próxima reconciliação (até 30 min). Segurar a marca d'água por causa dela poderia travar o incremental para sempre se o item continuasse inválido. A escolha foi um atraso limitado e declarado.

*Validação:* a suíte foi de 84 para 101 testes, todos passando, cada correção num commit separado. A pilha também foi testada em Docker derrubando o Postgres no meio: o coletor reconectou sozinho, sem novo login, sem 429 e sem erro inesperado.

*Lição:* os meus testes cobriam bem as falhas **do portal inteiro** (queda, 429, manutenção), mas não as falhas **de uma entrega só**. Essas exigem outro tipo de pergunta: "o que acontece com as outras?".

## O que aprendi

Eu venho de C, Python e algoritmos, e tinha pouca experiência com web e banco de dados. Este projeto foi a minha primeira integração "de verdade", e o código inteiro virou material de estudo: estou passando por ele parte por parte (cliente HTTP, sincronização, banco e tela) até conseguir explicar cada decisão sem consultar nada.

- **Estruturar dados:**
  - A chave primária é o que garante "sem duplicata"; não é o meu código que precisa lembrar disso.
  - Dinheiro vai em `NUMERIC` e não em `float`; horário vai sempre com fuso.
  - O histórico fica numa tabela separada, trocado inteiro numa transação.
  - Guardar o dado bruto (JSONB) protege contra campos novos.
  - Até uma fila pode ser só uma tabela.
- **Planejamento:**
  - Pedir o plano antes de qualquer código, e revisar esse plano com olhar crítico, mudou o projeto. A ordem do incremental, a ausência conservadora e a verificação em 3 níveis vieram dessa revisão, não do primeiro rascunho.
  - Priorizar (o que é obrigatório, o que é diferencial e o que corta se faltar tempo) e olhar o prazo real. A carga do portal leva mais de uma hora, então ela tinha que rodar cedo.
- **Arquitetura:**
  - Separar quem escreve (o coletor) de quem só lê (a tela), com o banco no meio e permissões diferentes.
  - Uma thread só, quando o gargalo é o limite do portal e não a velocidade.
  - Pensar em "o que acontece se cair no meio?" para cada passo.
- **Testes:**
  - Testar o caso difícil de cada etapa me deu mais segurança do que testar o caminho feliz.
  - A auditoria mostrou um ponto cego: eu pensava em "e se o portal inteiro cair?", mas não em "e se só uma entrega estiver ruim?".
  - Tudo passar no teste não quer dizer que funciona. O portal real recusou o cliente até descobrirmos o `X-RC-Client`.
- **Usar IA:** ela escreve rápido, mas erra com confiança (hipóteses erradas, documentação citando testes que não existiam). O meu trabalho foi direcionar, exigir prova (um teste que falha antes da correção) e entender o resultado o suficiente para defendê-lo.
