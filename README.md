# PV-SQL — Live Demo (self-contained)

A conversational data agent over the BIRD benchmark databases.
For every data question it **probes** the live database to ground itself,
builds a **constraint verification list** from the question and the probing
evidence, and repairs its SQL until every constraint passes — all visualized
live in the UI. Non-data messages (greetings, schema questions) are routed to
direct replies without triggering the SQL pipeline.

Everything needed is in this folder:

```
pv-sql-demo/
  backend/            Flask API + instrumented PV-SQL pipeline
    pv_sql.py         the PV-SQL core (grounding / generation / repair)
    openai_api.py     LLM client (Azure OpenAI, gpt-4o)
  frontend/           React UI (source + prebuilt dist/)
  data/bird/
    databases/        80 BIRD databases (11 dev + 69 train, ~32 GB)
    dev.json, train.json
  run.sh
```

## Quick start (Python only)

```bash
pip install -r backend/requirements.txt
./run.sh                 # → http://127.0.0.1:5050
```

The backend serves the prebuilt UI from `frontend/dist`, so Node is not required.

## Frontend development (optional)

```bash
cd frontend
npm install
npm run dev              # Vite dev server on :5173, proxies /api to :5050
npm run build            # refresh frontend/dist
```

The development server is for local use only (it binds to 127.0.0.1). Do not put it
behind a public address or tunnel: serve the built `frontend/dist` instead.

## Security notes

- Visitor and model-written SQL runs through `backend/sqlite_guard.py`, an SQLite
  authorizer that allows reads only and refuses `ATTACH`, `VACUUM INTO`, extension
  loading and unsafe pragmas, with a time limit per query. SQLite read-only mode
  alone does not stop `ATTACH` or `VACUUM INTO`.
- Database names from requests are checked against the databases directory.
- The backend listens on 127.0.0.1. Put a reverse proxy with per-visitor rate
  limits in front of it for a public deployment, since every question costs model calls.

## Notes

- **LLM credentials**: `backend/openai_api.py` contains the Azure OpenAI
  endpoint/key the demo uses (model `gpt-4o`). Replace them with your own if
  they stop working.
- **Port**: set `PORT=xxxx` before `./run.sh` to change it.
- Databases are opened read-only by the browsing API; the agent's probes and
  final queries run against the local SQLite files directly.
