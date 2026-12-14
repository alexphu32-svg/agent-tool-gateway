FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY approvals.py audit.py background.py database.py demo_tools.py gateway.py request_logs.py settings.py stub.py tool_control.py tool_credentials.py tool_filters.py ./
COPY tests/ ./tests/

CMD ["python", "-m", "uvicorn", "gateway:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
