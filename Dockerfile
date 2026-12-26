FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY pyproject.toml ./
COPY money_mintter ./money_mintter

RUN pip install --no-cache-dir --no-compile . && python -m money_mintter.main --help
VOLUME ["/app/logs", "/app/data/cache"]

ENTRYPOINT ["python", "-m", "money_mintter.main"]
CMD ["--check"]
