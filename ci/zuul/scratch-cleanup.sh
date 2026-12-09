#!/usr/bin/env bash
# cleanup post-run entry point; trusted post jobs pass their durable CI_SCRATCH_STATE/endpoints.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
build=${1:?Zuul build UUID required}
[[ $build =~ ^[0-9a-f]{32}$ ]] || { echo 'scratch-cleanup: invalid build UUID' >&2; exit 2; }
export GITHUB_RUN_ID=$build GITHUB_RUN_ATTEMPT=1 RUNNER_NAME=zuul-$build
export CI_SCRATCH_STATE=${CI_SCRATCH_STATE:-$HOME/zuul-scratch/$build}
endpoints=${GATE_ENDPOINTS:-/etc/aid-gate/endpoints.env}
if [ -r "$endpoints" ]; then
  for key in CI_SCRATCH_REGISTRY CI_RUN_NAMESPACE CI_SCRATCH_LIFECYCLE; do
    value=$(sed -n "s/^$key=//p" "$endpoints" | tail -n 1)
    [ -z "$value" ] || export "$key=$value"
  done
fi
export KUBERNETES_SERVICE_HOST=${KUBERNETES_SERVICE_HOST:-kubernetes.default.svc} KUBERNETES_SERVICE_PORT=${KUBERNETES_SERVICE_PORT:-443}
# fence: the trusted fence (scratch-retention.md, "Operator hook contract"), asked again while it fails rather than
# refuses (#2957), as gate.sh asks admit again (#2955). The hook asks ThunderBox's janitor, whose scratch-control answers
# a refusal with a 4xx (not this build's semaphore) and a failure with a 503: it could not decide, as when one read of
# Zuul's status timed out on a busy host. Fencing is idempotent by contract and a failed one leaves no receipt, so asking
# again is safe. A refusal, any other error, or a failure past SCRATCH_FENCE_SECONDS returns the hook's status: no
# manifest is deleted. The job holds aid-scratch-registry throughout, so the wait holds up only the next image job.
fence() {
  local deadline=$((SECONDS + ${SCRATCH_FENCE_SECONDS:-600})) pause=${SCRATCH_FENCE_PAUSE:-15} attempt=1 output code
  while :; do
    code=0
    output=$(/usr/local/libexec/aid-scratch-control fence 2>&1) || code=$?
    [ -z "$output" ] || printf '%s\n' "$output" >&2
    [ "$code" -ne 0 ] || return 0
    # The hook says `scratch-control fence: HTTP <status>: <reason>` for an answer it did not accept.
    if ! grep -q 'scratch-control fence: HTTP 5[0-9][0-9]: ' <<< "$output"; then
      echo "scratch-cleanup: fence refused or broken (exit $code): not asked again" >&2
      return "$code"
    fi
    if [ $((SECONDS + pause)) -ge "$deadline" ]; then
      echo "scratch-cleanup: fence still failing after $attempt attempts: giving up" >&2
      return "$code"
    fi
    echo "scratch-cleanup: fence failed (attempt $attempt), asking again in ${pause} s" >&2
    sleep "$pause"
    attempt=$((attempt + 1))
  done
}
# Always try pod cleanup; the trusted fence below must confirm consumers have actually stopped.
status=0
node ci/image-run.mjs cleanup || status=$?
if [ "${CI_SCRATCH_LIFECYCLE:-}" = 1 ]; then
  # Fail closed: no manifest deletion if fencing or receipt generation fails. Never ignore this error.
  fence
  node ci/scratch-lifecycle.mjs cleanup
fi
exit "$status"
