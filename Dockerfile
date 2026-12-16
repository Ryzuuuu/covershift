# syntax=docker/dockerfile:1
FROM python:3.11-slim AS build
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 COVERSHIFT_DATA=/data
COPY --from=build /install /usr/local
RUN useradd --system --uid 10001 --home /app covershift && mkdir -p /data && chown covershift /data
WORKDIR /app
COPY covershift ./covershift
USER covershift
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import os,urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:%s/readyz' % os.environ.get('PORT', '8000')).status != 200)"
# One worker on purpose: callouts are advanced by a single in-process clock.
# Hosts like Render pass the port in $PORT; exec keeps uvicorn as PID 1 so it gets stop signals.
CMD ["sh", "-c", "exec uvicorn covershift.api:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --forwarded-allow-ips '*' --no-server-header"]
