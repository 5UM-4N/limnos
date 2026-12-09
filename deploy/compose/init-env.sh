#!/bin/sh
# Writes deploy/compose/.env from .env.example, with a random value for every change-me placeholder.
# An existing .env keeps its values: only placeholders left in it, and keys it lacks, are filled in.
# Prints no secret except a newly generated first admin password for the admin panel, once.
#
#   deploy/compose/init-env.sh   # or: make init
set -eu
cd "$(dirname "$0")"
umask 077

# 48 hex digits: no spaces or quotes, so it is safe to splice into PG_DSN.
random() { od -An -tx1 -N24 /dev/urandom | tr -d ' \n'; }

# fill: copies stdin to stdout, with each KEY=change-me... line given a random value.
fill() {
  while IFS= read -r line || [ -n "$line" ]; do
    case $line in
    [A-Z]*=change-me*)
      key=${line%%=*}
      value=$(random)
      [ "$key" = CONTROL_ADMIN_PASSWORD ] && echo "$value" > .env.admin
      printf '%s=%s\n' "$key" "$value"
      ;;
    *) printf '%s\n' "$line" ;;
    esac
  done
}

trap 'rm -f .env.tmp .env.admin' EXIT
if [ -f .env ]; then
  fill < .env > .env.tmp
  # Keys added to .env.example since this .env was written.
  # shellcheck disable=SC2013 # keys are single words
  for key in $(sed -n 's/^\([A-Z_][A-Z0-9_]*\)=.*/\1/p' .env.example); do
    grep -q "^$key=" .env || grep "^$key=" .env.example | fill >> .env.tmp
  done
  if cmp -s .env .env.tmp; then
    echo "deploy/compose/.env already has every secret; nothing changed"
    exit 0
  fi
  action=updated
else
  fill < .env.example > .env.tmp
  action=created
fi
mv .env.tmp .env
echo "deploy/compose/.env $action with random secrets"
if [ -s .env.admin ]; then
  echo "First admin of the admin panel: user ${CONTROL_ADMIN_USER:-admin}, password $(cat .env.admin)"
  echo "You choose your own password at first sign-in. This is the only time it is printed."
fi
