#!/bin/sh
# ./make-cert.sh proxy     -> certs/proxy.key (stays here) and certs/proxy.pem (send this one to the other side)
# Each side makes its own key; only the .pem certificates are exchanged.  Valid for two years.
set -eu
name=${1:?usage: ./make-cert.sh proxy|strategy}
mkdir -p certs
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 730 -subj "/CN=cisp-$name" \
    -keyout "certs/$name.key" -out "certs/$name.pem"
chmod 600 "certs/$name.key"
openssl x509 -in "certs/$name.pem" -noout -fingerprint -sha256
