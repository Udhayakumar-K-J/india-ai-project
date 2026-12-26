FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN useradd --system --uid 10001 --create-home tomato
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

FROM base AS tools
COPY requirements-dev.txt ./
RUN python -m pip install --no-cache-dir -r requirements-dev.txt
COPY pyproject.toml ./
COPY tomato ./tomato
COPY scripts ./scripts
COPY tests ./tests
USER tomato
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS api
COPY tomato ./tomato
USER tomato
EXPOSE 8000
CMD ["sh", "-c", "exec python -m uvicorn tomato.main:app --host 0.0.0.0 --port ${PORT:-8000} --timeout-graceful-shutdown 12 --no-access-log"]
