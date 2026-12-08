#!/bin/sh
# Roda UMA vez, quando o volume do Postgres está vazio.
# Cria dois papéis (menor privilégio):
#   rc_coletor -> dono das tabelas, lê e escreve
#   rc_web     -> só SELECT (a interface nunca escreve)
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
     -v coletor_pw="$RC_COLETOR_DB_PASSWORD" -v web_pw="$RC_WEB_DB_PASSWORD" <<'EOSQL'
CREATE ROLE rc_coletor LOGIN PASSWORD :'coletor_pw';
CREATE ROLE rc_web LOGIN PASSWORD :'web_pw';
CREATE DATABASE rotacerta OWNER rc_coletor;
CREATE DATABASE rotacerta_teste OWNER rc_coletor;
REVOKE CONNECT ON DATABASE rotacerta FROM PUBLIC;
REVOKE CONNECT ON DATABASE rotacerta_teste FROM PUBLIC;
GRANT CONNECT ON DATABASE rotacerta TO rc_coletor, rc_web;
GRANT CONNECT ON DATABASE rotacerta_teste TO rc_coletor, rc_web;
EOSQL

for banco in rotacerta rotacerta_teste; do
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$banco" <<'EOSQL'
ALTER SCHEMA public OWNER TO rc_coletor;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO rc_web;
-- Toda tabela que o rc_coletor criar no futuro já nasce legível (e só legível) para o rc_web.
ALTER DEFAULT PRIVILEGES FOR ROLE rc_coletor IN SCHEMA public GRANT SELECT ON TABLES TO rc_web;
EOSQL
done
