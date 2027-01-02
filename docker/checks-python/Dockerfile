# Build it with `python -m airlock.control.images`.
# A sandbox has no network, so everything a repository's checks need must be in here.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc
RUN apk add --no-cache git
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt
ENV PYTHONDONTWRITEBYTECODE=1
