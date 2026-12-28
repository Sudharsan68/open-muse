# Starts the local database and the harness UI at http://localhost:8501
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) { python -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt
try { docker compose up -d } catch { Write-Warning "Could not start Postgres with Docker - is Docker Desktop running? $_" }
# Loopback only, unless Settings -> Phone app allows the phone (then the app itself turns away anyone who
# isn't on your Tailscale network or lacks the access key - see core/remote.py)
$address = & .\.venv\Scripts\python.exe -m core.remote
if (-not $address) { $address = "127.0.0.1" }
& .\.venv\Scripts\python.exe -m streamlit run app.py --server.address $address
