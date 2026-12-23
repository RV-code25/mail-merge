# Mail Merge Sender — Deploy Guide

## Local run
1. `pip install -r requirements.txt`
2. Copy `.env.example` values into environment variables (or set them in your terminal).
3. `python app.py`
4. Open http://127.0.0.1:5000

## Deploy on Render
1. Code-ai GitHub repo-la upload pannunga (`.env` file upload pannaadheenga).
2. Render → New → Web Service → repo select pannunga.
3. Build Command: `pip install -r requirements.txt`
4. Start Command: `gunicorn app:app --workers 1 --threads 8 --timeout 120`
5. Environment → `.env.example` la irukka variables ellaam add pannunga (passwords-um).
6. Persistent disk (paid plan): Mount path `/data`, then set `DB_PATH=/data/mailer.db`.
   Without a disk, sent history redeploy/restart-la azhinjidum, duplicate risk varum.

## Important
- Only ONE worker run pannanum (`--workers 1`), jobs memory-la irukkum.
- Render/Railway free plan outbound SMTP port 465 block pannalaam. Mail send aagaadhna, paid plan-la check pannunga.
- Stop button press pannaa current mail mudinja piragu stop aagum.
- Mailbox passwords code-la illa, environment variables-la mattum.
