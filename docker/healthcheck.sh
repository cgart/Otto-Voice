#!/bin/sh
exec curl -fsS "http://localhost:${OTTO_CONTROL_PORT:-8766}/healthz"
