#!/bin/sh
# Refresh the local direct ensemble from the latest cleaned climate export.
cd "$(dirname "$0")/.." || exit 1
.venv/bin/python scripts/retrain_model.py
