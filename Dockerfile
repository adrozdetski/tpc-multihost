FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY server ./server
COPY client ./client
RUN pip install --no-cache-dir .
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "server.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"]
