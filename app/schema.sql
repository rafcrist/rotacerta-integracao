-- Esquema da base local. Idempotente: o coletor aplica ao iniciar.
-- Instantes sempre em TIMESTAMPTZ (o Postgres guarda em UTC); conversão para Brasília só na tela.

CREATE TABLE IF NOT EXISTS entregas (
    codigo_rastreio          TEXT PRIMARY KEY,           -- chave natural: garante "uma vez só"
    nota_fiscal              TEXT,
    pedido_cliente           TEXT,
    destinatario_nome        TEXT,
    destinatario_cidade      TEXT,
    destinatario_uf          TEXT,
    origem_cidade            TEXT,
    origem_uf                TEXT,
    peso_kg                  NUMERIC(12, 3),
    volumes                  INTEGER,
    valor_mercadoria         NUMERIC(14, 2),
    valor_frete              NUMERIC(14, 2),
    status                   TEXT NOT NULL,               -- cru, como o portal informa
    previsao_entrega         DATE,
    entregue_em              TIMESTAMPTZ,
    criado_em_portal         TIMESTAMPTZ NOT NULL,
    atualizado_em_portal     TIMESTAMPTZ NOT NULL,
    versao_hash              TEXT NOT NULL,               -- hash dos campos do manual (detecta conteúdo diferente com mesmo horário)
    dados_brutos             JSONB NOT NULL,              -- objeto recebido (sem ocorrencias): preserva campos novos
    ultima_ocorrencia        JSONB,
    historico_versao         TIMESTAMPTZ,                 -- atualizado_em do detalhe que gerou o histórico gravado (NULL = nunca baixado)
    historico_hash           TEXT,
    historico_verificado_em  TIMESTAMPTZ,                 -- última vez que o histórico foi conferido com o portal
    primeira_vez_vista_em    TIMESTAMPTZ NOT NULL,
    ultima_vez_vista_em      TIMESTAMPTZ NOT NULL,
    suspeita_ausencia_em     TIMESTAMPTZ,                 -- não apareceu numa reconciliação completa
    ausente_desde            TIMESTAMPTZ                  -- ausência confirmada (detalhe respondeu 404)
);

CREATE INDEX IF NOT EXISTS ix_entregas_status ON entregas (status);
CREATE INDEX IF NOT EXISTS ix_entregas_atualizado ON entregas (atualizado_em_portal DESC);
CREATE INDEX IF NOT EXISTS ix_entregas_criado ON entregas (criado_em_portal DESC, codigo_rastreio);
CREATE INDEX IF NOT EXISTS ix_entregas_hist_verif ON entregas (historico_verificado_em NULLS FIRST);
CREATE INDEX IF NOT EXISTS ix_entregas_nf ON entregas (nota_fiscal);
CREATE INDEX IF NOT EXISTS ix_entregas_dest ON entregas (lower(destinatario_nome) text_pattern_ops);

CREATE TABLE IF NOT EXISTS ocorrencias (
    codigo_rastreio  TEXT NOT NULL REFERENCES entregas (codigo_rastreio) ON DELETE CASCADE,
    seq              INTEGER NOT NULL,                    -- posição no histórico do portal
    tipo             TEXT,
    descricao        TEXT,
    local            TEXT,
    ocorrido_em      TIMESTAMPTZ NOT NULL,
    dados_brutos     JSONB NOT NULL,
    PRIMARY KEY (codigo_rastreio, seq)                    -- impede ocorrência duplicada
);

-- Fila persistente de históricos a buscar (uma tarefa por entrega).
CREATE TABLE IF NOT EXISTS fila_historico (
    codigo_rastreio       TEXT PRIMARY KEY REFERENCES entregas (codigo_rastreio) ON DELETE CASCADE,
    versao_esperada       TIMESTAMPTZ NOT NULL,           -- o detalhe precisa ser pelo menos desta versão
    prioridade            SMALLINT NOT NULL,              -- 0 = mudança recente, 1 = carga/reconciliação/auditoria
    pendente_desde        TIMESTAMPTZ NOT NULL,
    tentativas            INTEGER NOT NULL DEFAULT 0,
    proxima_tentativa_em  TIMESTAMPTZ NOT NULL,
    ultimo_erro           TEXT
);
CREATE INDEX IF NOT EXISTS ix_fila_pronta ON fila_historico (proxima_tentativa_em, prioridade, pendente_desde);

-- Estado do coletor: exatamente uma linha (id = 1).
CREATE TABLE IF NOT EXISTS sync_estado (
    id                          SMALLINT PRIMARY KEY CHECK (id = 1),
    fase                        TEXT NOT NULL DEFAULT 'carga_inicial',
    carga_pagina                INTEGER NOT NULL DEFAULT 1,
    carga_total_paginas         INTEGER,
    carga_iniciada_em           TIMESTAMPTZ,              -- horário do PORTAL no início da carga
    marca_dagua                 TIMESTAMPTZ,              -- maior atualizado_em processado com sucesso
    ultimo_incremental_ok_em    TIMESTAMPTZ,
    ultima_reconciliacao_ok_em  TIMESTAMPTZ,
    ultima_resposta_ok_em       TIMESTAMPTZ,
    heartbeat_em                TIMESTAMPTZ,
    iniciado_em                 TIMESTAMPTZ,
    situacao_portal             TEXT NOT NULL DEFAULT 'desconhecida',
    situacao_coletor            TEXT NOT NULL DEFAULT 'inicializando',
    circuito                    TEXT NOT NULL DEFAULT 'fechado',
    falhas_seguidas             INTEGER NOT NULL DEFAULT 0,
    requisicoes_total           BIGINT NOT NULL DEFAULT 0,
    respostas_429_total         BIGINT NOT NULL DEFAULT 0,
    latencia_media_ms           DOUBLE PRECISION,
    ratelimit_limite            INTEGER,
    ratelimit_restante          INTEGER,
    divergencias_seguidas       INTEGER NOT NULL DEFAULT 0
);
INSERT INTO sync_estado (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- Uma linha por verificação de integridade (contagem / identidade / conteudo / auditoria_historico).
CREATE TABLE IF NOT EXISTS verificacoes (
    id            BIGSERIAL PRIMARY KEY,
    tipo          TEXT NOT NULL,
    iniciada_em   TIMESTAMPTZ NOT NULL,
    concluida_em  TIMESTAMPTZ,
    completa      BOOLEAN NOT NULL DEFAULT FALSE,
    escopo        TEXT NOT NULL,
    resultado     JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_verificacoes_tipo ON verificacoes (tipo, id DESC);

-- Últimos eventos do coletor (podados para não crescer sem limite).
CREATE TABLE IF NOT EXISTS eventos (
    id        BIGSERIAL PRIMARY KEY,
    em        TIMESTAMPTZ NOT NULL,
    nivel     TEXT NOT NULL,
    tipo      TEXT NOT NULL,
    mensagem  TEXT NOT NULL
);
