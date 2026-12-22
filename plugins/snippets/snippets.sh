#!/bin/sh
# The only request is an invoke of the `today` prefix, answered with the date to paste.
read -r request
id=$(printf '%s' "$request" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')
printf '{"id":%s,"action":{"paste":"%s"}}\n' "$id" "$(date +%Y-%m-%d)"
