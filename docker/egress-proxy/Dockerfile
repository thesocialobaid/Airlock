# Build it with `python -m airlock.control.egress`. The proxy has no dependencies.
# The model API key is never part of this image: it is handed over when the proxy starts.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc
COPY server.py /app/server.py
ENV PYTHONDONTWRITEBYTECODE=1
