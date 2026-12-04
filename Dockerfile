FROM python:3.13-slim
WORKDIR /app
# poppler-utils gives onboarding pdftotext, so quotes are checked against the PDF's own text
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils && apt-get clean
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home app && mkdir runtime && chown app runtime
COPY . .
USER app
# --forwarded-allow-ips: Cloud Run terminates TLS, so trust its headers to mark the cookie Secure.
CMD exec uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080} --ws-max-size 1500000 --forwarded-allow-ips='*'
