FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY data ./data
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
# ONE worker on purpose: per-rider locks are in-process (DB constraints still protect money across processes).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
