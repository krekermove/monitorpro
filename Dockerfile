FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY screen_parser.py store.py main.py ./

# Учёт слотов и last_screen.txt лежат здесь — папка монтируется как volume
RUN mkdir -p /app/data
ENV STATE_FILE=/app/data/state.json

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\",\"8080\")}/', timeout=4)"

CMD ["python", "main.py"]
