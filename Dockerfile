FROM python:3.11.18-alpine3.25@sha256:66efe2080936ef8bc36355278e0df15159d1287a020af34176d0079e9b8d4586
WORKDIR /app

# System deps (curl for healthcheck/debug, git for runtime version/repo checks)
RUN apk add --no-cache curl git \
    && apk upgrade --no-cache busybox ssl_client sqlite-libs  # security fixes newer than the base image

# ---- Dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir pip==26.3.1 setuptools==84.2.1 wheel==0.48.0 packaging==26.4 jaraco.context==6.1.2 backports.tarfile==1.2.0 \
    && pip install --no-cache-dir -r requirements.txt

# ---- App code
COPY app ./app

# ---- Conditional VERSION file (only for prod builds)
COPY VERSION* ./
# The * makes it optional - won't fail if VERSION doesn't exist

# ---- Version injection (for build-time override)
ARG REMEDIARR_VERSION=""
ENV REMEDIARR_VERSION=${REMEDIARR_VERSION}

# ---- Runtime
ENV PYTHONUNBUFFERED=1
CMD ["python", "-c", "import os, uvicorn; uvicorn.run('app.main:app', host=os.getenv('APP_HOST','0.0.0.0'), port=int(os.getenv('APP_PORT','8189')), proxy_headers=True)"]
