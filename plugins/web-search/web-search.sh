#!/bin/sh
# The only request is an invoke of the fallback, whose `arg` is the whole query.
exec jq -c '{id, action: {open_url: ("https://duckduckgo.com/?q=" + (.arg | @uri))}}'
