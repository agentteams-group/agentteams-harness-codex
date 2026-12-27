#!/bin/bash
# Disposable compatibility probe for an unpatched upstream CLI.
exec /usr/local/bin/codex app-server "$@"
