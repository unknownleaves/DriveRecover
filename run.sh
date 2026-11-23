#!/bin/bash
# Runs DriveRecover from source on macOS or Linux (asks for your password for drive access).
cd "$(dirname "$0")" && exec python3 DriveRecover.py "$@"
