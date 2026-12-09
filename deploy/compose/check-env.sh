#!/bin/sh
# Refuses to start the stack while .env still holds a placeholder secret or a value the stack can't
# use. Runs in the check-env service, with .env as its environment. Prints only variable names.
set -u
fail=0
problem() { echo "deploy/compose/.env: $*" >&2; fail=1; }

for name in $(env | sed -n 's/^\([A-Z_][A-Z0-9_]*\)=change-me.*/\1/p'); do
  problem "$name is still the change-me placeholder from .env.example"
done
[ ${#QUACK_TOKEN} -ge 4 ] || problem "QUACK_TOKEN needs at least 4 characters"
for name in PG_PASSWORD GATEWAY_PG_PASSWORD; do
  eval "value=\${$name:-}"
  case $value in
  *[[:space:]\'\"\\]*) problem "$name can't contain spaces, quotes or backslashes: it goes into a connection string" ;;
  esac
done

if [ $fail = 1 ]; then
  cat >&2 << 'EOF'

The stack won't start until this is fixed. Run `make init` to replace placeholders with random
values, keeping every other value in .env, then `make up` again. If this stack's data was created
with the placeholder PG_PASSWORD, `make init` changes it and PostgreSQL will refuse the new one:
put the old value back in .env, or start over with `make down`, which deletes the stack's data.
EOF
  exit 1
fi
