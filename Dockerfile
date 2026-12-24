FROM golang:1.24-alpine AS lux-builder
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOBIN=/out go install github.com/iawia002/lux@dd00f6d258d80b6684a0b9402d7124e5c18ef42f

FROM python:3.13-slim AS app

# Установка системных зависимостей (ffmpeg для yt-dlp, шрифты для демотиваторов)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Установка uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Установка Deno (JS runtime для yt-dlp)
COPY --from=denoland/deno:bin /deno /bin/deno

# Настройка переменных окружения uv
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"


WORKDIR /app

# Копируем метаданные проекта и ставим зависимости (с кешированием uv)
COPY pyproject.toml uv.lock* ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Копируем исходный код и устанавливаем проект
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

FROM app AS worker
COPY --from=lux-builder /out/lux /usr/local/bin/lux
