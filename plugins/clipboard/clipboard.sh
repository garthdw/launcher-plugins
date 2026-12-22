#!/bin/sh
# The only request is an invoke of `clear`, once confirmed; "nothing" closes the panel.
read -r request
id=$(printf '%s' "$request" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')
printf '' | pbcopy
printf '{"id":%s,"action":"nothing"}\n' "$id"
