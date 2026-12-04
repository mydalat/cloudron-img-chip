#!/bin/bash
# check-image-secrets.sh: fail when an image's build history or config carries a secret-named variable.
#   test/check-image-secrets.sh <image>
#   test/check-image-secrets.sh --self-test     prove the patterns catch the names this app uses (S3_SECRET_KEY…)
# Build-arg values also show up as "RUN |N NAME=value" in history.
set -euo pipefail
# Upper-case names (the convention for environment variables) count when the keyword is anywhere in them: S3_SECRET_KEY,
# PGPASSWORD, APIKEY, NPM_CONFIG__AUTHTOKEN. Lower-case names count when the keyword starts them or follows "_"
# (github_token, s3_secret_key), so ordinary words such as "monkey=" or "turkey=" do not. Matching is case-sensitive.
NAME_UPPER='[A-Z0-9_]*(KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|SA_JSON)[A-Z0-9_]*='
NAME_LOWER='([a-z0-9_]*_)?(key|secret|token|password|credential|sa_json)[a-z0-9_]*='
NAME="(${NAME_UPPER}|${NAME_LOWER})"
# A name starts the line or follows a space, ';', a quote, a backtick, '=', '&', '(', '{' or '|' (as in && or "NAME=…"
# or (NAME=…)); after '-' it is an option such as --keyring= or apt-key=, not a name.
OPEN='[[:space:];"'"'"'`=&(|{]'
START="(^|${OPEN})"
HISTORY_RE="^([Ee][Nn][Vv]|[Aa][Rr][Gg])([[:space:]]|.*${OPEN})${NAME}|^RUN \|[0-9]+([[:space:]]|.*${OPEN})${NAME}"
CONFIG_RE="^${NAME}"

history_hits() { grep -E "${HISTORY_RE}" || true; }
config_hits() { grep -E "${CONFIG_RE}" || true; }

if [[ "${1:-}" == --self-test ]]; then
  fail=0
  for line in 'ENV S3_SECRET_KEY=x' 'ARG S3_ACCESS_KEY=abc' 'RUN |1 GH_TOKEN=x /bin/sh -c true' 'ENV DB_PASSWORD=x API_KEY2=y' 'ARG github_token=x' 'env s3_secret_key=x' \
      'RUN |1 V=1 /bin/sh -c export "S3_SECRET_KEY=x"' 'RUN |1 V=1 /bin/sh -c true&&S3_ACCESS_KEY=x run' 'ENV A=S3_SECRET_KEY=x' \
      "RUN |1 V=1 /bin/sh -c export 'GH_TOKEN=x'" 'RUN |1 V=1 /bin/sh -c (API_KEY=x run)' 'RUN |1 V=1 /bin/sh -c true||DB_PASSWORD=x run' \
      'ENV PGPASSWORD=x' 'ENV APIKEY=x' 'ARG NPMTOKEN=x' 'ENV GITHUBTOKEN=x' 'ENV MYSQLPASSWORD=x' 'ENV ACCESSKEY=x' \
      'ENV NPM_CONFIG__AUTHTOKEN=x' 'ENV OPENAI_APIKEY=x' 'RUN |1 DBPASSWORD=x /bin/sh -c true' \
      'RUN |1 V=1 /bin/sh -c echo `S3_SECRET_KEY=x`' 'RUN |1 V=1 /bin/sh -c {GH_TOKEN=x;}' \
      'ENV GDRIVE_API_KEY=x' 'ARG GDRIVE_API_KEY=x' 'RUN |1 GDRIVE_API_KEY=x /bin/sh -c true' \
      'ENV GDRIVE_SA_JSON_B64=x' 'ARG GDRIVE_SA_JSON_B64=x' 'RUN |1 GDRIVE_SA_JSON_B64=x /bin/sh -c true' 'ENV GOOGLE_CREDENTIALS=x'; do
    [[ -n "$(printf '%s\n' "${line}" | history_hits)" ]] || { echo "self-test: history pattern missed: ${line}"; fail=1; }
  done
  for line in 'ENV HF_HOME=/app/code/models' 'ENV HF_HUB_OFFLINE=1' 'RUN |1 YQVERSION=4.53.6 /bin/bash -c curl' 'RUN |1 V=1 /bin/sh -c gpg --keyring=/usr/share/k.gpg x' \
      'RUN |1 V=1 /bin/sh -c apt-key=1 x' 'ENV monkey=1' 'RUN |1 V=1 /bin/sh -c turkey=2 x' 'RUN |1 V=1 /bin/sh -c monkey=1 x'; do
    [[ -z "$(printf '%s\n' "${line}" | history_hits)" ]] || { echo "self-test: history pattern false positive: ${line}"; fail=1; }
  done
  for name in S3_SECRET_KEY GDRIVE_API_KEY GDRIVE_SA_JSON_B64 PGPASSWORD APIKEY api_token; do
    [[ -n "$(printf '%s=x\n' "${name}" | config_hits)" ]] || { echo "self-test: config pattern missed ${name}"; fail=1; }
  done
  [[ -z "$(printf 'HF_HUB_DISABLE_TELEMETRY=1\nPATH=/usr/bin\nmonkey=1\n' | config_hits)" ]] || { echo "self-test: config pattern false positive"; fail=1; }
  [[ "${fail}" == 0 ]] && echo "self-test passed"
  exit "${fail}"
fi

IMAGE="${1:?usage: test/check-image-secrets.sh <image> | --self-test}"
hits="$(docker history --no-trunc --format '{{.CreatedBy}}' "${IMAGE}" | sed -E 's#^/bin/(ba)?sh -c \#\(nop\) +##' | history_hits)"
env_hits="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "${IMAGE}" | config_hits)"
if [[ -n "${hits}${env_hits}" ]]; then
  # Print names only, never values.
  printf '%s\n%s\n' "${hits}" "${env_hits}" | grep -oE "${START}${NAME}" | sed -E "s/^${OPEN}//; s/=\$//" | sort -u | sed 's/^/secret-named variable: /'
  exit 1
fi
echo "no secret-named variables in ${IMAGE}"
