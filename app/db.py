"""Conexão com o PostgreSQL e aplicação do esquema."""

import logging
from pathlib import Path

import psycopg

from app.relogio import Relogio

log = logging.getLogger(__name__)
ESQUEMA = Path(__file__).with_name("schema.sql")


def conectar(url: str) -> psycopg.Connection:
    # autocommit=True: nada fica numa transação implícita. Quando precisamos de atomicidade,
    # abrimos uma explicitamente com `with conn.transaction():` (BEGIN ... COMMIT/ROLLBACK).
    return psycopg.connect(url, autocommit=True, connect_timeout=5)


def conectar_com_espera(url: str, relogio: Relogio, parar=lambda: False) -> psycopg.Connection:
    """Tenta conectar até conseguir (o banco pode ainda estar subindo ou ter caído)."""
    espera = 1.0
    while True:
        try:
            return conectar(url)
        except psycopg.OperationalError as erro:
            if parar():
                raise
            log.warning("banco indisponível (%s); nova tentativa em %.0fs", type(erro).__name__, espera)
            relogio.dormir(espera)
            espera = min(espera * 2, 30.0)


def aplicar_esquema(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute(ESQUEMA.read_text(encoding="utf-8"))
