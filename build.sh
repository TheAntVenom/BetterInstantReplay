#!/bin/sh
# Builds out/better-instant-replay.zip for Decky Loader's "Install plugin from ZIP".
set -e
cd "$(dirname "$0")"
rm -rf out && mkdir -p out/better-instant-replay
cp -r plugin.json package.json main.py dist LICENSE README.md out/better-instant-replay/
(cd out && zip -qr better-instant-replay.zip better-instant-replay)
echo "Built out/better-instant-replay.zip"
