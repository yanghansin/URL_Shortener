FROM python:3.12-slim
WORKDIR /app

# shared/ utilities (logging, request_id, base62) are copied from the repo
# root so the service can `from shared.x import y` without cross-service imports.
COPY shared/ ./shared/

COPY services/counter/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY services/counter/ .

ENV PYTHONPATH=/app

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
