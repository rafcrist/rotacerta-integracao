"""Fonte de tempo injetável.

O coletor nunca chama time.sleep/datetime.now diretamente: usa um Relogio.
Nos testes, o RelogioFalso faz "dormir" avançar o tempo na hora, sem esperas reais.
"""

import time
from datetime import UTC, datetime, timedelta


class Relogio:
    def agora(self) -> datetime:
        """Instante atual em UTC (com fuso)."""
        return datetime.now(UTC)

    def monotonico(self) -> float:
        """Segundos que só andam para frente (para medir intervalos)."""
        return time.monotonic()

    def dormir(self, segundos: float) -> None:
        if segundos > 0:
            time.sleep(segundos)


class RelogioFalso(Relogio):
    def __init__(self, inicio: datetime | None = None) -> None:
        self._agora = inicio or datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
        self._mono = 1000.0
        self.dormido_total = 0.0

    def agora(self) -> datetime:
        return self._agora

    def monotonico(self) -> float:
        return self._mono

    def dormir(self, segundos: float) -> None:
        if segundos > 0:
            self.avancar(segundos)
            self.dormido_total += segundos

    def avancar(self, segundos: float) -> None:
        self._agora += timedelta(seconds=segundos)
        self._mono += segundos
