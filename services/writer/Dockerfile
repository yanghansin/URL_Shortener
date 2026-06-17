FROM python:3.12-slim
WORKDIR /app

# shared/ utilities (logging, request_id, base62) copied from repo root.
COPY shared/ ./shared/

COPY services/writer/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY services/writer/ .

ENV PYTHONPATH=/app

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8002"]
