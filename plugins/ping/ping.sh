#!/bin/sh
# The only request is an invoke of the prefix, whose `arg` is the host. Each line ping writes
# streams the output so far into the detail, as a partial answer; the last answer isn't partial.
read -r request
id=$(printf '%s' "$request" | jq .id)
host=$(printf '%s' "$request" | jq -r '.arg // ""')

answer() {
  jq -cn --argjson id "$id" --argjson partial "$1" --arg text "$2" \
    '{id: $id, partial: $partial, detail: [{title: "Output", text: $text}]}'
}

if [ -z "$host" ]; then
  jq -cn --argjson id "$id" '{id: $id, error: "Type a host to ping"}'
  exit
fi

ping -c 5 -- "$host" 2>&1 | {
  output=""
  while IFS= read -r line; do
    output="$output$line
"
    answer true "$output"
  done
  answer false "$output"
}
