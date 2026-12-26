#!/bin/sh
# compose passes every listed variable, set or not: drop the empty ones so goose falls back to
# its own defaults instead of reading GOOSE_PROVIDER="" as a provider name.
for name in $(env | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=$/\1/p'); do
  unset "$name"
done
exec "$@"
