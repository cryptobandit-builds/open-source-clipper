#!/usr/bin/env bash
# Install the system tools Open Source Clipper needs: Python 3, ffmpeg, and
# (optionally) Ollama for free local AI. Python packages are installed by
# start.sh / `pip install -r requirements.txt` into a virtualenv.
set -euo pipefail

have() { command -v "$1" >/dev/null 2>&1; }

if [[ "$(uname)" == "Darwin" ]]; then
  if ! have brew; then
    echo "Homebrew is required on macOS: https://brew.sh"; exit 1
  fi
  have python3 || brew install python
  have ffmpeg  || brew install ffmpeg
  if ! have ollama; then
    read -r -p "Install Ollama for free local AI clip selection? [y/N] " yn
    [[ "$yn" =~ ^[Yy] ]] && brew install ollama
  fi
elif have apt-get; then
  sudo apt-get update
  sudo apt-get install -y python3 python3-venv ffmpeg
  if ! have ollama; then
    echo "Optional: install Ollama from https://ollama.com/download"
  fi
else
  echo "Please install Python 3.10+, ffmpeg and (optionally) Ollama with your package manager."
fi

echo
echo "Done. Next steps:"
echo "  ollama serve &                 # if using the local AI provider"
echo "  ollama pull llama3.1:8b        # or any model; set CLIPPER_OLLAMA_MODEL"
echo "  ./start.sh                     # launches the web UI"
