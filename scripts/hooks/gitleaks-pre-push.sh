#!/bin/sh
# pre-push: scan every commit being pushed that the remote does not have yet.
# Run by pre-commit (.pre-commit-config.yaml), which puts gitleaks on PATH and
# sets PRE_COMMIT_TO_REF / PRE_COMMIT_REMOTE_NAME.
set -eu
to="${PRE_COMMIT_TO_REF:-HEAD}"
remote="${PRE_COMMIT_REMOTE_NAME:-origin}"
exec gitleaks git --redact --no-banner --log-opts="$to --not --remotes=$remote" .
