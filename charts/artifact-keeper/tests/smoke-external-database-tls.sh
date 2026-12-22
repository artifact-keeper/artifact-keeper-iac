#!/usr/bin/env bash
# Test libpq with the rendered PGSSLMODE and a local CA fixture.
# The render tests check the projected CA path and JDBC options.
set -euo pipefail

chart=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
pg_bin="${PG_BIN:-$(pg_config --bindir)}"
export LC_ALL=C

mode=$("${HELM:-helm}" template tls-smoke "$chart" \
  --set secrets.existingSecret=render-test --set postgres.enabled=false \
  --set externalDatabase.host=localhost --set externalDatabase.tls.sslMode=verify-full \
  --set externalDatabase.tls.caSecret=smoke-ca | python3 -c '
import sys
import yaml

for doc in yaml.safe_load_all(sys.stdin):
    if (doc and doc["kind"] == "Deployment"
            and doc["metadata"]["name"].endswith("-backend")):
        container = doc["spec"]["template"]["spec"]["containers"][0]
        print(next(item["value"] for item in container["env"] if item["name"] == "PGSSLMODE"))
        break
else:
    raise SystemExit("Backend Deployment absent from chart render")
')
[ "$mode" = verify-full ]

work=$(mktemp -d)
cleanup() {
  "$pg_bin/pg_ctl" -D "$work/data" -m immediate stop >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

for ca in trusted untrusted; do
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
    -keyout "$work/$ca.key" -out "$work/$ca.pem" -days 1 -subj "/CN=$ca PostgreSQL test CA" \
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    >"$work/openssl.log" 2>&1
done
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
  -keyout "$work/server.key" -out "$work/server.csr" -subj '/CN=localhost' >>"$work/openssl.log" 2>&1
chmod 0600 "$work/server.key"
printf '%s\n' 'subjectAltName=DNS:localhost' 'extendedKeyUsage=serverAuth' >"$work/server.ext"
openssl x509 -req -in "$work/server.csr" -CA "$work/trusted.pem" -CAkey "$work/trusted.key" \
  -CAcreateserial -out "$work/server.pem" -days 1 -extfile "$work/server.ext" >>"$work/openssl.log" 2>&1

# Ask the OS for an unused loopback port to avoid the runner's default cluster.
port=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
"$pg_bin/initdb" -D "$work/data" --no-locale --username=tls_smoke --auth=trust >/dev/null
cat >>"$work/data/postgresql.conf" <<CONFIG
listen_addresses = '127.0.0.1'
port = $port
unix_socket_directories = ''
ssl = on
ssl_cert_file = '$work/server.pem'
ssl_key_file = '$work/server.key'
CONFIG
"$pg_bin/pg_ctl" -D "$work/data" -l "$work/server.log" -w start || {
  cat "$work/server.log" >&2
  exit 1
}

query() {
  PGSSLMODE="$mode" PGSSLROOTCERT="$1" PGHOST="$2" PGHOSTADDR=127.0.0.1 PGPORT="$port" \
    "$pg_bin/psql" --no-password -XAt -U tls_smoke -d postgres \
    -c 'SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()'
}

[ "$(query "$work/trusted.pem" localhost)" = t ]
if error=$(query "$work/untrusted.pem" localhost 2>&1); then
  echo "verify-full accepted a certificate from the wrong CA" >&2
  exit 1
fi
printf '%s\n' "$error" | grep -qi 'certificate verify failed'
if error=$(query "$work/trusted.pem" mismatch.example.test 2>&1); then
  echo "verify-full accepted a certificate for the wrong hostname" >&2
  exit 1
fi
printf '%s\n' "$error" | grep -qi 'does not match host name'
echo "PostgreSQL verify-full accepted the trusted server and rejected the wrong CA and hostname"
