# Uma imagem única para coletor, web, portal falso e testes (mesmo código, comandos diferentes).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY portal_falso ./portal_falso
COPY tests ./tests
COPY pyproject.toml .

# Não rodar como root dentro do container.
RUN useradd --create-home --uid 10001 rc
USER rc
