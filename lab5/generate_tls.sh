#!/bin/bash

set -eu
umask 077

mkdir -p tls

# Создаём локальный CA
openssl req -x509 -newkey rsa:4096 -nodes \
  -keyout tls/ca.key \
  -out tls/ca.crt \
  -days 365 \
  -subj "/CN=DevOps Lab CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"

# Создаём ключ и запрос на сертификат
openssl req -new -newkey rsa:2048 -nodes \
  -keyout tls/server.key \
  -out tls/server.csr \
  -subj "/CN=gitlab.lab.test"

cat > tls/server.ext <<'EOF'
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:gitlab.lab.test,DNS:registry.lab.test,DNS:keycloak.lab.test
EOF

# Подписываем сертификат локальным CA
openssl x509 -req \
  -in tls/server.csr \
  -CA tls/ca.crt \
  -CAkey tls/ca.key \
  -CAcreateserial \
  -out tls/server.crt \
  -days 365 \
  -sha256 \
  -extfile tls/server.ext

chmod 644 tls/ca.crt tls/server.crt

echo "TLS certificates generated"
