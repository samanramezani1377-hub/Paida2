#!/usr/bin/env bash
sudo apt-get update
sudo apt-get install --yes zstd zip unzip
python3 -m pip install --upgrade pip
python3 -m pip install "psycopg[binary]==3.2.*" "zstandard>=0.23,<1" requests "pyvespa[feed]==1.2.13"
