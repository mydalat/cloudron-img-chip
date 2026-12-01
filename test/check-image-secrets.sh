#!/bin/bash
# check-image-secrets.sh: fail when an image's build history or config carries a secret-named variable.
#   test/check-image-secrets.sh <image>
#   test/check-image-secrets.sh --self-test     prove the patterns catch the names this app uses (S3_SECRET_KEY…)
# Names may use any case, digits and underscores; build-arg values also show up as "RUN |N NAME=value" in history.
set -euo pipefail
# The keyword starts the name or follows "_" (S3_SECRET_KEY, GH_TOKEN, API_KEY2), so words such as "monkey=" do not count.
NAME='([A-Z0-9_]*_)?(KEY|SECRET|TOKEN|PASSWORD)[A-Z0-9_]*='
# A name starts the line or follows a space, ';', a quote, '=', '&', '(' or '|' (as in && or "NAME=…" or (NAME=…)); after '-'
# it is an option such as --keyring= or apt-key=, not a name.
START="(^|[[:space:];\"'=&(|])"
HISTORY_RE="^(ENV|ARG)([[:space:]]|.*[[:space:];\"'=&(|])${NAME}|^RUN \|[0-9]+([[:space:]]|.*[[:space:];\"'=&(|])${NAME}"
CONFIG_RE="^${NAME}"

history_hits() { grep -Ei "${HISTORY_RE}" || true; }
config_hits() { grep -Ei "${CONFIG_RE}" || true; }

if [[ "${1:-}" == --self-test ]]; then
  fail=0
  for line in 'ENV S3_SECRET_KEY=x' 'ARG S3_ACCESS_KEY=abc' 'RUN |1 GH_TOKEN=x /bin/sh -c true' 'ENV DB_PASSWORD=x API_KEY2=y' 'ARG github_token=x' 'env s3_secret_key=x' \
      'RUN |1 V=1 /bin/sh -c export "S3_SECRET_KEY=x"' 'RUN |1 V=1 /bin/sh -c true&&S3_ACCESS_KEY=x run' 'ENV A=S3_SECRET_KEY=x' \
      "RUN |1 V=1 /bin/sh -c export 'GH_TOKEN=x'" 'RUN |1 V=1 /bin/sh -c (API_KEY=x run)' 'RUN |1 V=1 /bin/sh -c true||DB_PASSWORD=x run'; do
    [[ -n "$(printf '%s\n' "${line}" | history_hits)" ]] || { echo "self-test: history pattern missed: ${line}"; fail=1; }
  done
  for line in 'ENV HF_HOME=/app/code/models' 'ENV HF_HUB_OFFLINE=1' 'RUN |1 YQVERSION=4.53.6 /bin/bash -c curl' 'RUN |1 V=1 /bin/sh -c gpg --keyring=/usr/share/k.gpg x' 'RUN |1 V=1 /bin/sh -c apt-key=1 x' 'ENV monkey=1' 'RUN |1 V=1 /bin/sh -c turkey=2 x'; do
    [[ -z "$(printf '%s\n' "${line}" | history_hits)" ]] || { echo "self-test: history pattern false positive: ${line}"; fail=1; }
  done
  [[ -n "$(printf 'S3_SECRET_KEY=x\n' | config_hits)" ]] || { echo "self-test: config pattern missed S3_SECRET_KEY"; fail=1; }
  [[ -n "$(printf 'api_token=x\n' | config_hits)" ]] || { echo "self-test: config pattern missed a lower-case name"; fail=1; }
  [[ -z "$(printf 'HF_HUB_DISABLE_TELEMETRY=1\nPATH=/usr/bin\n' | config_hits)" ]] || { echo "self-test: config pattern false positive"; fail=1; }
  [[ "${fail}" == 0 ]] && echo "self-test passed"
  exit "${fail}"
fi

IMAGE="${1:?usage: test/check-image-secrets.sh <image> | --self-test}"
hits="$(docker history --no-trunc --format '{{.CreatedBy}}' "${IMAGE}" | sed -E 's#^/bin/(ba)?sh -c \#\(nop\) +##' | history_hits)"
env_hits="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "${IMAGE}" | config_hits)"
if [[ -n "${hits}${env_hits}" ]]; then
  # Print names only, never values.
  printf '%s\n%s\n' "${hits}" "${env_hits}" | grep -oEi "${START}${NAME}" | sed -E "s/^[[:space:];\"'=&(|]//; s/=\$//" | sort -u | sed 's/^/secret-named variable: /'
  exit 1
fi
echo "no secret-named variables in ${IMAGE}"
