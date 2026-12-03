#!/bin/sh
set -e
mkdir -p /app/data /app/work /projects
exec python /app/app.py
