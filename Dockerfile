FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY . .
RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
# No access log from uvicorn: our middleware logs each request as JSON with its correlation
# ID and route template (raw paths and query strings stay out of the logs).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000",      "--no-access-log", "--timeout-graceful-shutdown", "20"]
