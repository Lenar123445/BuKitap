#!/usr/bin/env bash
# Local Ubuntu 24.04 installation; never modifies the system package database.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
project_dir="$PWD"
mkdir -p .runtime/debs .runtime/root data/tessdata
if ! command -v tesseract >/dev/null && [[ ! -x .runtime/root/usr/bin/tesseract ]]; then
  (
    cd .runtime/debs
    apt-get download tesseract-ocr libtesseract5 liblept5 libarchive13t64 \
      libcairo2 libpango-1.0-0 libpangocairo-1.0-0 libharfbuzz0b libfontconfig1 \
      libpixman-1-0 libpangoft2-1.0-0 libthai0 libdatrie1 libgraphite2-3 \
      libxcb-render0 libxcb-shm0 libxrender1 libxext6 libgif7 libwebpmux3 libopenjp2-7
    for package in *.deb; do dpkg-deb -x "$package" "$project_dir/.runtime/root"; done
  )
fi
if [[ ! -s data/tessdata/tat_cyrl.traineddata ]]; then
  curl --fail --location --retry 2 --max-time 180 \
    https://huggingface.co/yasalma/tatar-ocr-tesseract/resolve/main/tat_cyrl.traineddata \
    -o data/tessdata/tat_cyrl.traineddata.tmp
  mv data/tessdata/tat_cyrl.traineddata.tmp data/tessdata/tat_cyrl.traineddata
fi
printf '%s\n' 'OCR готов. Модель: yasalma/tatar-ocr-tesseract, Apache-2.0.'
