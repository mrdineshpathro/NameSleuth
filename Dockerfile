FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NAMESLEUTH_API_HOST=0.0.0.0 \
    NAMESLEUTH_API_PORT=8000
WORKDIR /app

COPY pyproject.toml README.md LICENSE namesleuth.py namesleuth_api.py ./
RUN python -m pip install --no-cache-dir '.[api]'

EXPOSE 8000
CMD ["namesleuth-api"]
