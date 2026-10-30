FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# OpenSSL 3.5's post-quantum key share gets Telegram handshakes reset;
# see openssl-classic.cnf.
COPY openssl-classic.cnf /etc/ssl/openssl-classic.cnf
ENV OPENSSL_CONF=/etc/ssl/openssl-classic.cnf

COPY ./app /app
COPY ./prompts /app/prompts
COPY ./config /app/config

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
