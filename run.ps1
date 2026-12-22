# Starts the local database and the harness UI at http://localhost:8501
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) { python -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt
try { docker compose up -d } catch { Write-Warning "Could not start Postgres with Docker - is Docker Desktop running? $_" }
& .\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1
