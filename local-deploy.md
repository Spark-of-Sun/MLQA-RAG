# Run Cyte on your own computer

This guide takes you from a fresh clone to a working Cyte at http://localhost:3000: the public website, sign-in,
organizations and workspaces, document upload, and cited answers. It takes about 30 minutes the first time, most of it
in the Auth0 dashboard and downloads.

Running Cyte for personal, study or other noncommercial use is allowed by the licence ([LICENSE.md](LICENSE.md)).
Commercial use needs a separate licence (contact@onekami.site). Deploying to a public server is covered in
[docs/deploy.md](docs/deploy.md).

## What you need

| | |
| --- | --- |
| Computer | Linux or macOS (on Windows, use WSL 2). 8 GB of memory, 10 GB of free disk |
| [Docker](https://docs.docker.com/engine/install/) | Docker Engine with Compose v2. On Linux, add your user to the `docker` group (`sudo usermod -aG docker $USER`, then log in again) |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Installs the Python dependencies. It downloads Python 3.14 by itself if you do not have it |
| [Node.js 24](https://nodejs.org/) and pnpm | After installing Node, run `corepack enable` once; it provides the pnpm version the project pins |
| git | To clone the repository |
| An [Auth0](https://auth0.com/signup) account | The free plan is enough. Cyte signs people in with Auth0 |
| A [Gemini API key](https://aistudio.google.com/apikey) | The free tier is enough to try it. Used for answers and search embeddings |

These local ports must be free: 3000 (website), 8000 (API), 5434 (PostgreSQL), 6432 (PgBouncer), 6380 (Valkey),
6333 and 6334 (Qdrant), 8333 (SeaweedFS), 8200 (OpenBao). Every service listens on `127.0.0.1` only.

Optional: [gitleaks](https://github.com/gitleaks/gitleaks/releases). `make setup` enables the repository's commit
hook, which scans each commit for secrets and refuses to commit when gitleaks is missing. You only need it if you
commit changes.

## 1. Get the code

```sh
git clone https://github.com/Spark-of-Sun/MLQA-RAG.git
cd MLQA-RAG
```

## 2. Set up Auth0 (once)

Sign in to the [Auth0 dashboard](https://manage.auth0.com/). A new account comes with a tenant; its domain looks like
`dev-abc123.us.auth0.com`.

1. **The application** that signs people in to the website: Applications → Applications → **Create Application** →
   name it `Cyte (localhost)` → **Regular Web Applications** → Create. On its **Settings** tab:
   - Allowed Callback URLs: `http://localhost:3000/auth/callback`
   - Allowed Logout URLs: `http://localhost:3000`
   - Allowed Web Origins: `http://localhost:3000`
   - Save. Note the **Domain**, **Client ID** and **Client Secret** at the top.
2. **The API** the website calls on your behalf: Applications → APIs → **Create API**.
   - Name: `Cyte API`. Identifier: any URL-shaped name, for example `https://api.cyte.local` (it does not have to
     exist, and it cannot be changed later). Signing algorithm: **RS256**.
3. **Sign-up:** Authentication → Database → `Username-Password-Authentication` must be enabled for your application
   (it is by default), with sign-ups allowed. You can also use Google sign-in (Authentication → Social).

On the first sign-in Auth0 asks you to allow the application to access your account. That is normal for
`localhost` applications; Auth0 always asks there.

## 3. Create `.env`

```sh
cp .env.example .env
```

Open `.env` and fill in section 1. Everything else already works as it is.

| Setting | Value |
| --- | --- |
| `AUTH0_DOMAIN` | the application's Domain, without `https://` |
| `AUTH0_CLIENT_ID_BFF` | the application's Client ID |
| `AUTH0_CLIENT_SECRET_BFF` | the application's Client Secret |
| `AUTH0_AUDIENCE_MAIN` | the API's Identifier, exactly as you typed it, for example `https://api.cyte.local` |
| `GEMINI_API_KEY` | your Gemini key |

Leave section 2 (`<generated>`) alone: the next step fills it with random values. `.env` is ignored by git; never
commit it. A value left as `<PLACEHOLDER>` counts as not set.

To answer with another model provider (Anthropic, OpenAI, Groq, Ollama on your machine, and others), set
`LLM_PROVIDER`, `LLM_MODEL` and that provider's key in section 6. A Gemini key is still needed for search embeddings.

## 4. Install and start

```sh
make setup    # Python and frontend dependencies, generated secrets in .env, Docker containers, database migrations
make doctor   # checks settings, database, Auth0, the answer model and embeddings; prints names, never values
make start    # builds the website and starts it with the API
```

`make setup` starts PostgreSQL 18 with pgvector, PgBouncer, Valkey, Qdrant, SeaweedFS and OpenBao in Docker and
applies the migrations. The first run downloads the container images and dependencies, which takes a few minutes.
`make doctor` must show no `FAIL` lines; each line names the setting or service to fix.

When `make start` prints the App and API addresses, open **http://localhost:3000** (use `localhost`, not
`127.0.0.1`: Auth0 returns to the exact address you configured). The API runs on http://127.0.0.1:8000. The first
question downloads the re-ranker model (about 130 MB) into `data/models/`. Ctrl+C stops both processes; the
containers keep running in the background.

## 5. Try it

1. Open http://localhost:3000 → **Get started** → sign up → **Create an organization**. You are its Super Admin.
2. **Manage admins → Generate code.** Copy the invite link; the code is shown only once.
3. In a private browser window, open the link, sign up with a second account and send the join request. Approve it in
   the first window. The second account now runs a workspace as its admin.
4. Add documents as that admin. Either upload files in **Library**, or load the public test corpus:

   ```sh
   make corpus                                           # downloads the public documents and checks every SHA-256
   make load-corpus EMAIL=<the admin's email> DOMAIN=legal   # DOMAIN=legal, medical or all
   ```

5. **Ask** a question about the documents, for example "When must the severance benefit be paid?". Click a citation
   number to see the highlighted passage, and open *verification details* to see each check the sentence passed. Ask
   something the documents do not cover to see a refusal.
6. **Manage members → Generate code** invites a member to the workspace, the same way as step 3.
7. **Audit trail** lists what happened in your scope. **Verify hash chain** checks that no audit record was changed.

Some features are switched off by default (section 11 of `.env`), for example chats with follow-up questions
(`FEATURE_CHATS`) and profiles (`FEATURE_PROFILES`). Set one to `on` and restart to try it.

## Everyday commands

| Command | What it does |
| --- | --- |
| `make start` | Production build of the website, then the website and API (stop with Ctrl+C) |
| `make dev` | The same with hot reload, for changing the code |
| `make down` | Stop the Docker containers; your data is kept |
| `make up` | Start the containers again and apply any new migrations |
| `make db-reset` | **Delete all local data** (database, vectors, files, keys) and start empty |
| `make doctor` | Check the setup again |
| `make lint` | Formatting, lint, import rules and the frontend type check |
| `make help` | Every target |

## Automated checks

These drive the whole product through real Auth0 accounts; nothing is simulated. They need a second Auth0 application
for the sign-in helper:

1. Auth0 → Applications → **Create Application** → `Cyte harness` → Regular Web Applications. Allowed Callback URLs:
   `http://127.0.0.1:8765/callback`. Put its Client ID and Secret in `AUTH0_CLIENT_ID_HARNESS` and
   `AUTH0_CLIENT_SECRET_HARNESS` in `.env`. In Applications → APIs → your API → Settings, turn on **Allow Offline
   Access**: the helper keeps each test account signed in with a refresh token.
2. Sign each test account in once:

   ```sh
   uv run python tools/auth_harness.py serve &
   uv run python tools/auth_harness.py url --label demo-alice   # open the URL and sign in as that account
   ```

   Labels: `demo-alice`, `demo-bob`, `demo-carol`, `demo-dave`, `demo-erin`, `demo-frank` (`make demo`),
   `demo-newcomer` (`make demo-web`), `eval-owner`, `eval-admin` (`make eval`). A missing label stops the command with
   a message naming it.

| Command | What it checks |
| --- | --- |
| `make demo` | Onboarding, approvals, uploads, row-level isolation, cited answers, refusals, suspension and the audit chain, through the API with real Gemini calls, in a separate `lmqa_demo` database |
| `make demo-web` | Signed-in browsers against the built website: role routing, 404 for forbidden pages, the BFF, the CSP and that no token reaches a page (run `make build` first) |
| `make eval` | Retrieval quality on the public corpus (recall@k, MRR, nDCG, abstention) against `eval/floors.toml`; `ARGS=--answers` adds end-to-end answers |

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `make doctor` shows `FAIL` | Fix the setting or service it names, then run it again |
| `permission denied` from Docker | Your user is not in the `docker` group yet (see "What you need"); log out and in again |
| A port is already in use | Stop the program using it, or change the port in `.env` (for example `LMQA_DB_PORT`, `API_PORT` together with `LMQA_API_INTERNAL_URL`) |
| Auth0 says "Callback URL mismatch" | The Allowed Callback URLs of the application must be exactly `http://localhost:3000/auth/callback` |
| Sign-in fails with "state is invalid" | Open the site at `http://localhost:3000`, not `127.0.0.1` |
| Answers fail with a quota error (429) | The free Gemini tier allows a limited number of requests per day; wait, use a key with billing, or another provider |
| The database refuses its password after you edited `.env` | The passwords are stored in the Docker volume. Put the old values back, or `make db-reset` (deletes local data) |
| Out of memory | Close other programs; keep `RERANK_MODEL` at the small default; ClamAV (`make up-scan`) needs another 1.2 GB |
