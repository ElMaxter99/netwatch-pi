FROM python:3.12-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates iproute2 iputils-ping tzdata \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
COPY netwatch.py probes.py alerts.py incidents.py wifi.py heartbeat.py ./
COPY ui/ ./ui/
CMD ["python", "netwatch.py"]
