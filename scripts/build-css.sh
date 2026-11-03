#!/bin/sh
# Rebuild the stylesheet with the Tailwind standalone CLI. Node is not required.
set -eu
cd "$(dirname "$0")/.."

os="$(uname -s)"
arch="$(uname -m)"
case "$os-$arch" in
  Linux-x86_64) asset="tailwindcss-linux-x64" ;;
  Linux-aarch64) asset="tailwindcss-linux-arm64" ;;
  Darwin-arm64) asset="tailwindcss-macos-arm64" ;;
  Darwin-x86_64) asset="tailwindcss-macos-x64" ;;
  *)
    echo "Unsupported platform: $os-$arch" >&2
    exit 1
    ;;
esac

mkdir -p bin
bin_path="bin/tailwindcss"
if [ ! -x "$bin_path" ]; then
  echo "Downloading Tailwind standalone CLI ($asset)..."
  curl -fsSL -o "$bin_path" "https://github.com/tailwindlabs/tailwindcss/releases/download/v3.4.17/$asset"
  chmod +x "$bin_path"
fi

"$bin_path" -c tailwind.config.js -i static/css/input.css -o static/css/app.css --minify
echo "Wrote static/css/app.css"
