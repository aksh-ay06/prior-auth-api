# Two targets from one file:
#   runtime (default, last stage): what runs in production (ECS); no test tooling.
#   test:                          runtime + pytest/ruff + the test suite (docker compose "tests").
FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv
RUN useradd --create-home --uid 10001 appuser
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY alembic.ini ./
COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts

FROM base AS test
COPY requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY pytest.ini ruff.toml ./
COPY tests ./tests
RUN chown appuser /srv
USER appuser
CMD ["pytest", "-q"]

FROM base AS runtime
USER appuser
EXPOSE 8000
# No access log from uvicorn: our middleware logs each request as JSON with its correlation
# ID and route template (raw paths and query strings stay out of the logs).
# --proxy-headers: behind a load balancer (e.g. AWS ALB terminating TLS), trust its
# X-Forwarded-Proto/For so redirects keep https. Tasks only accept traffic from the load
# balancer's security group, hence FORWARDED_ALLOW_IPS="*" by default.
ENV FORWARDED_ALLOW_IPS="*"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--proxy-headers", "--timeout-graceful-shutdown", "20"]
