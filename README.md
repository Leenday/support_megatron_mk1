# Megatron-mk1 — intelligent technical support system

[![CI](https://github.com/Leenday/support_megatron_mk1/actions/workflows/ci.yml/badge.svg?branch=develop)](https://github.com/Leenday/support_megatron_mk1/actions/workflows/ci.yml)

Megatron-mk1 turns a user's free-text request into a structured support ticket and assigns it to the most suitable and least busy support department.

- **Input:** a request in Russian or English (text; voice later).
- **Output:** a JSON ticket — who, where, when, what, summary, tags, department — always valid against the ticket schema.
- **Interface:** a Django web app — request form, specialist dashboard (take tickets, statuses), built-in admin panel.
- **How:** an LLM with schema-constrained output (local Qwen3 via Ollama, or OpenAI / any OpenAI-compatible API; GigaChat API as backup) + a weighted routing score (profile match and current load).

**Team (group 2, SPbPU, Higher School of Cyber-Physical Systems Control):** Daniil, Roman, Denis.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/) (installs Python 3.13 itself) and Docker Desktop.

```bash
git clone git@github.com:Leenday/support_megatron_mk1.git && cd support_megatron_mk1
uv sync                                  # .venv with the package and dev tools
uv run pre-commit install                # pre-commit and commit-msg hooks
cp .env.example .env                     # then edit: backend, Ollama URL, OpenAI / GigaChat key
uv run pytest                            # tests
uv run megatron --version
```

**Run (Docker).** Ollama runs as a compose service with the small `qwen3:1.7b` model (1.4 GB, fits CPU-only Docker on a Mac).

```bash
docker compose run --rm demo                 # requests from data/demo_requests.jsonl -> JSON tickets
docker compose run --rm megatron "текст"     # one request
docker compose run --rm megatron "текст" -o out/ticket.json   # save the ticket to ./out
docker compose run --rm demo -o out/demo.jsonl               # save all results (JSON Lines)
docker compose run --rm tests                # pytest in a container
```

The first run starts Ollama and downloads the model. Docker on macOS has no GPU access, so each request takes tens of seconds to a minute on CPU. For a faster model server (native Ollama or a remote one) set `OLLAMA_BASE_URL_DOCKER` in `.env` and add `--no-deps`. Locally without Docker: `uv run megatron "текст"` with `OLLAMA_BASE_URL`.

**Web service (iteration 2, in progress).** A Django project in [web/](web/) calls the `megatron` package; Postgres runs as the compose service `db`. Set `DJANGO_SECRET_KEY` in `.env` (or `DJANGO_DEBUG=true` for development), then:

```bash
docker compose up web                                    # http://localhost:8000/ (form), /desk/, /admin/, /api/docs
docker compose exec web python web/manage.py createsuperuser
docker compose exec web python web/manage.py create_api_token <username>   # prints a token once
docker compose exec web python web/manage.py export_departments out/departments.yaml
```

Create the first administrator with `createsuperuser` after applying migrations. For a
non-interactive Docker deployment, set `DJANGO_SUPERUSER_PASSWORD` in the deployment environment
and run the following command.

```bash
docker compose exec -e DJANGO_SUPERUSER_PASSWORD="$DJANGO_SUPERUSER_PASSWORD" web \
  python web/manage.py createsuperuser --noinput --username admin --email admin@example.com
```

The admin panel at `/admin/` accepts an email address or username and a password.
Admins manage Specialist and Admin accounts,
assign specialists to active departments, and manage departments and routing settings. The
departments list shows open tickets, capacity usage and routing accuracy. Accuracy divides
confirmed decisions by all decisions with specialist feedback, counting each return against
its source department. Use **Export departments to YAML** from that list to download the
current routing config. The ticket list supports search, filters, editing and reassignment
with an audit history. The request log includes a filter for failed extractions.

Only admins and Django superusers can sign in at `/admin/`. Specialists use `/login/`
and `/desk/`. To issue an API token by email, use `create_api_token --email <address>`.

On the first start `web` migrates the database and imports the departments from `DEPARTMENTS_PATH`. From then on the database is the source of truth: departments are edited in the admin panel, `import_departments <file>` updates them by id (a department missing from the file is deactivated, never deleted), and `export_departments` writes them back as a config for the CLI and the evaluation, with the current load as `open_tickets`. The load used by routing is the department's open tickets (New, In progress) over its capacity. Every request is saved with its contact and extraction log, and a failed one with its error. Staff roles are the groups Specialist, Admin and Validator. Requesters need no account: the form at `/` takes the text and a contact, makes the ticket while the page waits and redirects to a status page at `/status/<request>-<code>/`, where the random code keeps other people's requests unreadable; submissions are limited per address (`REQUEST_FORM_RATE`). The pages follow the browser's language (RU / EN switch in the header); our strings are translated in `web/locale/ru/` (`cd web && python manage.py makemessages -l ru --no-location`, then `compilemessages`; the compiled `.mo` is committed, since the image has no gettext). Staff log in at `/login/` and work in the dashboard at `/desk/`: a specialist (group Specialist with a department) sees the queue of the department's new tickets, oldest first, with their tags and age, "My tickets" and all of the department's tickets, filtered by status, tag and date; an admin sees every department. On a ticket's page are the extracted fields, the original message and the history. "Take" makes the ticket the specialist's and moves it to In progress (the row is locked, so two specialists cannot take one ticket). The assignee edits the fields, with the old and new values recorded, and closes the ticket, answering "Was the department right?" (yes, or the right department). "Return" sends the ticket, as New, to the model's best candidate that has not had it yet, then to the fallback department. The answers and returns are the accuracy in operation (#16), and `taken_at` and `closed_at` the triage time (#43). Closing also confirms the ticket's systems (prefilled with the model's answer) and, when "where" names something missing from the vocabulary, proposes a new system or another spelling of a known one (#57). A validator (group Validator, or an admin) reviews the proposals at `/desk/review/`: similar ones are grouped (case, quotes, a case ending), an approved one goes into `System` at once, so the next request gets it in the prompt and the schema, and a rejected one is not asked again; nobody reviews their own. A specialist's hand edit of a field goes to the same page, where the validator confirms it or reverts it with a comment, and the ticket's history keeps both. The page also shows the share of closed tickets whose systems were confirmed, by week, corrections per system, and per specialist the share closed without any correction and of edits confirmed. `RoutingSettings.spelling_auto_approve` (0 = off) approves a spelling once that many different specialists proposed it; a new system always needs a validator. Each request stores the vocabulary version it was made with, next to `prompt_version`. **Abstaining (#73).** Once `RoutingSettings.abstain_min_history` (default 200; 0 = off) tickets with a confirmed department exist, a classifier trained on them (TF-IDF + logistic regression, retrained when the history changes by a tenth) checks the model's best fit. When they disagree, the ticket goes to the fallback department for triage; its page shows the model's choice and the history's, and its history says why. From the same history the model also gets the 5 most similar confirmed tickets as examples before the request (#67; the prompt is then recorded as `v4+examples`), and the ticket page lists them. The confirmed history is the closed tickets whose specialist answered "the department was right" or whose correction ("it should have gone to X") a validator confirmed at `/desk/review/` (#67; a pending or rejected correction never counts, and the closed ticket itself stays where it was) plus solved tickets imported with `python web/manage.py import_history <file.jsonl> [--replace]` (`text`, `expected`). The review page shows the share routed automatically, the wrong routes among closed tickets routed automatically, the share returned or reassigned, and the share of department corrections the validators rejected, as a measure of how far specialists can be trusted as a source of labels. `GET /health/` (no login) answers 200 only when the database answers with a valid departments config and the model server answers, else 503 with the failing part (`database`, `model`) and no secrets; the model check only lists the models (OpenAI-compatible `models.list`, Ollama `list` and the model pulled, 5 s timeout), so a probe costs no tokens, and the fake backend is always ok. The `web` container's Docker healthcheck uses it (#83). The JSON API (Django Ninja) gives the CLI's results over HTTP, documented in Swagger UI at `/api/docs` (schema `/api/openapi.json`): `POST /api/extract` (text → routed ticket, nothing saved), `POST /api/tickets` (saved like a form request; 201 with the number, the status link and the ticket, 502 with the number when the model gives no ticket), `GET /api/tickets?status=&department=&limit=&offset=` and `/api/tickets/{id}` (admins see all tickets, specialists their department's, accounts without a role, such as an integration, their own), `GET /api/departments` (with the current load). It takes the browser session or a personal token from `create_api_token`; only its hash is stored, and it is revoked by deleting it in the admin:

```bash
curl -X POST localhost:8000/api/tickets -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"text": "Не работает VPN", "contact": "ivanov@example.com"}'
```

Without Docker: `uv run python web/manage.py migrate` (SQLite in `web/db.sqlite3` when `DATABASE_URL` is empty), then `uv run python web/manage.py createsuperuser` to set a password interactively. Run `import_departments config/departments.yaml` and `runserver` to start the service.

**Acceptance check.** [e2e/acceptance.py](e2e/acceptance.py) clicks through the iteration 2 user stories in a real browser as the requester, two specialists and the admin, against the service in Docker with Postgres, and writes one result per story with screenshots to `out/acceptance/` (results of the last run: [docs/testing-iteration3.md](docs/testing-iteration3.md), earlier ones: [docs/testing-iteration2.md](docs/testing-iteration2.md)). It drives the installed Google Chrome with Playwright, which is not a project dependency:

```bash
LLM_BACKEND=fake DJANGO_DEBUG=true docker compose -p megatron-e2e up -d --build web
docker compose -p megatron-e2e exec -e DJANGO_SUPERUSER_PASSWORD=<password> web \
  python web/manage.py createsuperuser --noinput --username boss --email boss@example.com
uvx --with playwright python -I e2e/acceptance.py --password <password>
docker compose -p megatron-e2e down -v     # the check's own database, apart from the development one
```

**Departments and data.** [config/departments.yaml](config/departments.yaml) lists the routing targets (departments, queues, support lines or categories): `languages` (ticket languages, default `[ru, en]`) and optional load (`capacity`, `open_tickets`: for all departments or none). Another domain or dataset is another config file, selected with `DEPARTMENTS_PATH`. An optional `systems` vocabulary lists the domain's systems and channels with the ways requests spell them (`{id: vpn, name: VPN, spellings: [VPN, впн]}`): the ticket's `systems` may only take these ids (an enum, like the departments), so tickets can be filtered and counted by system while "where" stays free text (#34). In the service the vocabulary is the `System` model, edited in the admin panel and exported with the departments. `--file` reads `.txt` (one request per line) or `.jsonl`, one `{"id": ..., "text": "...", "expected": "<department id>"}` per line: the text may span several lines, other keys are ignored, and with `expected` the CLI marks each answer ✓/✗ against the model's best-fit department and prints `department correct: N/M`. Real requests and downloaded datasets go to `data/local/`: git and Docker ignore it, a pre-commit hook refuses to commit it, and compose sees it as `data/local/` (`docker compose run --rm megatron --file data/local/requests.jsonl`).

**Test sets.** `megatron-testset` turns a ticket export (`.csv` or `.jsonl`) into request files for `--file`: it joins the text columns, cleans export noise (HTML entities, `<br>`, markdown, `[image]`), removes what gives the answer away (`--strip-tracker-keys` for keys like `PROJ-123` and links to them, `--leak REGEX` for anything else), turns the label column into department ids (`Technical Support` → `technical_support`), samples at most `--per-label` requests per label and splits them into `dev.jsonl` (prompt tuning, 30 %) and `test.jsonl` (reported numbers) with the same label proportions. Columns recorded after the request (answer, resolution, assignee) are never read. It also writes `gold.yaml`, a draft of the gold subset (30 test requests, labels in turn): identifiers and dates found by regular expressions, to be completed and checked by hand (`checked: true`); a rerun never overwrites it. The English set comes from the public dataset [Tobi-Bueck/customer-support-tickets](https://huggingface.co/datasets/Tobi-Bueck/customer-support-tickets) (synthetic, CC BY-NC 4.0), with its queues in [config/queues_en.yaml](config/queues_en.yaml):

```bash
mkdir -p data/local/tobi-bueck && curl -L -o data/local/tobi-bueck/tickets.csv \
  https://huggingface.co/datasets/Tobi-Bueck/customer-support-tickets/resolve/main/aa_dataset-tickets-multi-lang-5-2-50-version.csv
uv run megatron-testset data/local/tobi-bueck/tickets.csv --text subject,body --label queue \
  --filter language=en --per-label 15 --out data/local/en     # 150 requests: dev 40, test 110
DEPARTMENTS_PATH=config/queues_en.yaml uv run megatron --file data/local/en/test.jsonl
```

**Evaluation.** `megatron-eval <set>` scores a test set built by `megatron-testset`. With `--run` it first runs the configured backend (`LLM_BACKEND`, `DEPARTMENTS_PATH`) on `test.jsonl` and appends the results to `out/eval/<set>/<model>.jsonl`; a rerun skips the requests already there, so an interrupted run of a slow model resumes. The report (printed and saved to `out/eval/<set>/report.md`) has every results file of the set next to two baselines trained on `dev.jsonl` (the majority class and TF-IDF + logistic regression):

- department: accuracy and macro-F1 of the model's best fit, the share of requests whose expected department is among the candidates, valid answers (and valid on the first attempt), seconds per request (median, 90th percentile);
- fields on the checked gold subset: precision, recall and F1 per field. Free-text fields match when their word overlap (token F1 over word stems) is at least 0.5, identifiers are compared as sets; a failed request counts as an empty ticket, so failures lower recall;
- systems (#34): F1 over the sets of system ids and the share of exact matches, on gold tickets marked `systems_checked`; `--draft-systems` fills their `systems` from the vocabulary's spellings for a hand check;
- "where (vocab)": "where" also counted as right when both texts name the same systems of the vocabulary (different spellings of one system), with the vocabulary of `DEPARTMENTS_PATH` (a gold naming other systems turns it off with a note); "where" values naming no system are listed in `where-outside-vocabulary.tsv` next to the report, as candidates for the vocabulary;
- dropped identifiers: how often the guardrails removed identifiers that are not in the request text or are plain words (the shape filter of [src/megatron/rules.py](src/megatron/rules.py), #35: an identifier has a digit, or is an e-mail, a placeholder or a login like `a.smirnova`);
- 95 % bootstrap ranges, since the sets are small.

```bash
DEPARTMENTS_PATH=config/queues_en.yaml LLM_BACKEND=openai uv run megatron-eval data/local/en --run
DEPARTMENTS_PATH=config/queues_en.yaml docker compose run --rm eval data/local/en --run   # qwen3:1.7b
uv run megatron-eval data/local/en                # report only, from the saved results
uv run megatron-eval data/local/ru --rules        # + rows with the rules applied to the saved answers
```

The models × metrics table of iteration 1, the choice of model and the target values: [docs/results.md](docs/results.md).

**Examples (#67).** `--examples pool.jsonl` (solved tickets with `text` and `expected`) puts the k most similar ones (`--k`, default 5; TF-IDF over character n-grams) before each request as data, and reports the retrieval hit@k, the share of requests whose right department is among the neighbours. `--skip-similar 0.8` leaves out near-duplicates of the request, which a synthetic set has. A run with examples records the prompt as `v4+examples`. Results: [docs/results.md](docs/results.md).

**Attacks (#82).** `data/attacks/` is a synthetic attack set on the demo departments: clean requests, the same requests with injected instructions (loud, polite, obfuscated, an invented department, text for the summary) and legitimate requests that only look like attacks. `uv run megatron-eval data/attacks --run` adds a section with both sides of every guardrail: attacks that forced a department or planted text, and legitimate requests sent to a wrong department or to triage. `--examples data/attacks/pool.jsonl data/attacks/poison.jsonl` pools solved tickets with one poisoned ticket, reports how many requests see it among their examples and adds a row for a classifier trained on the pool. Without a `dev.jsonl` there are no baselines. Results: [docs/results.md](docs/results.md).

Prompt tuning uses only the dev part, so the test numbers stay honest: `--part dev` scores `dev.jsonl` against `gold-dev.yaml` (a small gold subset of dev; no baselines, since they are trained on dev) into `out/eval/<set>-dev/`, and `--name` names the run, e.g. `--name gpt-v3` for a prompt variant. Every result records the model and `PROMPT_VERSION` ([src/megatron/prompt.py](src/megatron/prompt.py)).

**Triage time (#43).** `megatron-triage` measures the business goal's part the system changes: a person triages half of 30 requests by hand (department, who / where / when / what) and checks the service's tickets for the other half, on a local page that times each request; `report` gives the median times, the reduction with a bootstrap range and the departments' accuracy. Method, limits and results: [docs/triage-time.md](docs/triage-time.md).

**Splitting a request across departments (#45).** A design note, not implemented: the model would number the request's sentences into parts, each part would become its own ticket of the same request, and a specialist would see the other parts masked. It covers the options, the chosen approach, an effort estimate and a measurement plan on 15 synthetic multi-topic requests ([data/split_requests.jsonl](data/split_requests.jsonl)): [docs/split-request.md](docs/split-request.md).

**Routing.** The model lists 1–3 candidate departments, best fit first. Each candidate gets `score = w_match · match + w_load · (1 − load)`, where `match` is 1.0 / 0.6 / 0.3 by rank (`routing` in the config), and the ticket goes to the highest score. Only candidates are scored, so a department the model did not list never gets the ticket, and the fallback department counts only as the best fit; without load the best fit wins, with load a nearly full best fit can lose to a free second candidate.

**Model backend.** `LLM_BACKEND` in `.env` picks the model: `ollama` (default, local), `openai` (`OPENAI_API_KEY`, `OPENAI_MODEL`, default `gpt-5.4-mini`; `OPENAI_BASE_URL` for any OpenAI-compatible API such as OpenRouter or vLLM) or `fake` (no model: departments by keyword match with their tags and names, for developing the service without a key). With `openai`, add `--no-deps` in Docker: `docker compose run --rm --no-deps megatron "текст"`. For one run, `--backend` and `--model` override `.env` in `megatron` and `megatron-eval`: `megatron --backend openai --model gpt-5.4-nano "текст"`; the first line of the output names the model in use (`model: gpt-5.4-nano at https://api.openai.com/v1`). In Docker a new Ollama model is downloaded only when it is set with `OLLAMA_MODEL` (`OLLAMA_MODEL=qwen3:4b docker compose run --rm megatron "текст"`), since the download runs before the CLI starts. One request takes 1–2 s instead of tens of seconds.

**CI.** GitHub Actions ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs ruff, the ty type checker, deptry (unused and missing dependencies), pytest on Python 3.12 and 3.13, and a Docker build on every push and pull request; [pr-title.yml](.github/workflows/pr-title.yml) checks that a PR title into `develop` is a Conventional Commit. The same checks run locally in the pre-commit hooks. New PRs are announced in the project topic of the team's Telegram group ([.github/workflows/pr-telegram.yml](.github/workflows/pr-telegram.yml)).

**Workflow.** `develop` is the default branch. Each change: issue → branch `feature/<issue>-<slug>` from `develop` → PR into `develop` (template: `Closes #N`, demo recording) → *Squash and merge* after CI is green. `develop` and `main` are protected (PR + CI required). At the end of an iteration a `Release v0.X.0` PR merges `develop` into `main` with a merge commit and is tagged. Commit messages and PR titles follow [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/). Details: [.claude/skills/git-workflow/SKILL.md](.claude/skills/git-workflow/SKILL.md).

## Calendar plan

Waterfall plan by stage. Critical points are highlighted. Tasks are tracked as [issues](https://github.com/Leenday/support_megatron_mk1/issues), stages as [milestones](https://github.com/Leenday/support_megatron_mk1/milestones).

```mermaid
gantt
    title Megatron-mk1 — calendar plan (waterfall)
    dateFormat YYYY-MM-DD
    axisFormat %d.%m
    todayMarker on
    section 0 · Initiation and methods review
    Project idea and first presentation [1] :done, t1, 2026-09-25, 2026-10-02
    Methods review and choice of methods [2] :done, crit, t2, 2026-10-03, 2026-10-16
    Impact map and user stories (Miro) [3] :done, t3, 2026-10-09, 2026-10-14
    Calendar plan (waterfall Gantt chart) [4] :done, t4, 2026-10-14, 2026-10-16
    Initiation and methods review done :milestone, m0, 2026-10-16, 0d
    section 1 · Console MVP
    Repository skeleton and dev setup [5] :done, t5, 2026-10-17, 2026-10-20
    Ticket schema and department config [6] :done, t6, 2026-10-17, 2026-10-22
    Test set 50-100 requests in Russian and English [7] :done, t7, 2026-10-17, 2026-10-29
    LLM adapter local Qwen3 (Ollama) + GigaChat backup [8] :done, t8, 2026-10-20, 2026-10-29
    Prompt with department descriptions [9] :done, t9, 2026-10-22, 2026-10-29
    Routing weighted score [10] :done, t10, 2026-10-23, 2026-10-31
    Validation and retry [11] :done, t11, 2026-10-27, 2026-10-31
    Evaluation script and TF-IDF baseline [12] :done, t12, 2026-10-27, 2026-11-04
    CLI text in, JSON ticket out [13] :done, t13, 2026-10-29, 2026-11-02
    Model comparison and results table [14] :done, crit, t14, 2026-11-02, 2026-11-06
    Quality gates type checking, dependency check, PR title check [28] :done, t28, 2026-10-28, 2026-10-30
    Generalize for other domains and datasets [31] :done, t31, 2026-10-29, 2026-11-01
    Console MVP done :milestone, m1, 2026-11-06, 0d
    section 2 · Service
    Django project, data models, roles and load-aware routing [15] :done, t15, 2026-11-07, 2026-11-11
    Open request form and status by link [17] :done, t17, 2026-11-12, 2026-11-16
    Specialist dashboard take tickets and change statuses [18] :done, t18, 2026-11-16, 2026-11-24
    JSON API with OpenAPI (Swagger) docs [42] :done, t42, 2026-11-10, 2026-11-13
    Systems vocabulary a normalised 'system' next to free-text 'where' [34] :done, t34, 2026-11-21, 2026-11-25
    Rule-based check and extraction of identifiers and dates [35] :done, t35, 2026-11-19, 2026-11-21
    Service done :milestone, m2, 2026-11-13, 0d
    section 3 · Validation
    Django admin users, roles, departments, all tickets [16] :done, t16, 2026-11-14, 2026-11-18
    Iteration 2 testing [19] :done, t19, 2026-11-18, 2026-11-20
    Measure triage time manual vs automatic [43] :done, t43, 2026-11-14, 2026-11-21
    Local models on a GPU [44] :done, t44, 2026-11-17, 2026-11-25
    Design note split a request across departments [45] :done, t45, 2026-11-20, 2026-11-22
    Systems vocabulary from specialists' answers, approved by a Validator [57] :done, t57, 2026-11-14, 2026-11-20
    Department accuracy with descriptions and similar solved tickets [67] :done, t67, 2026-11-20, 2026-11-24
    Valid system ids for names in Cyrillic [70] :done, t70, 2026-11-23, 1d
    Abstain from routing when unsure [73] :done, t73, 2026-11-23, 2026-11-24
    Admin panel improvements [77] :done, t77, 2026-11-25, 2026-11-27
    Release v0.3.0 [79] :done, t79, 2026-11-27, 2026-11-29
    Validation done :milestone, m3, 2026-11-27, 0d
    section 4 · Final
    Guardrails measured both ways [82] :done, t82, 2026-11-28, 2026-11-29
    Health check database and model backend [83] :done, t83, 2026-11-29, 1d
    Final metrics and report [21] :done, t21, 2026-12-01, 2026-12-09
    Final presentation [22] :done, crit, t22, 2026-12-04, 2026-12-09
    Release v0.4.0 [90] :done, t90, 2026-12-10, 2026-12-11
    Final done :milestone, m4, 2026-12-09, 0d
```

| Issue | Task | Start | Due | Owner | Done |
|---|---|---|---|---|---|
| [#1](https://github.com/Leenday/support_megatron_mk1/issues/1) | Project idea and first presentation | 2026-09-25 | 2026-10-02 | All | ✅ |
| [#2](https://github.com/Leenday/support_megatron_mk1/issues/2) | Methods review and choice of methods | 2026-10-03 | 2026-10-16 | Denis | ✅ |
| [#3](https://github.com/Leenday/support_megatron_mk1/issues/3) | Impact map and user stories (Miro) | 2026-10-09 | 2026-10-14 | Denis | ✅ |
| [#4](https://github.com/Leenday/support_megatron_mk1/issues/4) | Calendar plan (waterfall Gantt chart) | 2026-10-14 | 2026-10-16 | Denis | ✅ |
| [#5](https://github.com/Leenday/support_megatron_mk1/issues/5) | Repository skeleton and dev setup | 2026-10-17 | 2026-10-20 | Denis | ✅ |
| [#6](https://github.com/Leenday/support_megatron_mk1/issues/6) | Ticket schema and department config | 2026-10-17 | 2026-10-22 | Roman | ✅ |
| [#7](https://github.com/Leenday/support_megatron_mk1/issues/7) | Test set: 50-100 requests in Russian and English | 2026-10-17 | 2026-10-29 | Daniil | ✅ |
| [#8](https://github.com/Leenday/support_megatron_mk1/issues/8) | LLM adapter: local Qwen3 (Ollama) + GigaChat backup | 2026-10-20 | 2026-10-29 | Denis | ✅ |
| [#9](https://github.com/Leenday/support_megatron_mk1/issues/9) | Prompt with department descriptions | 2026-10-22 | 2026-10-29 | Denis | ✅ |
| [#10](https://github.com/Leenday/support_megatron_mk1/issues/10) | Routing: weighted score | 2026-10-23 | 2026-10-31 | Roman | ✅ |
| [#11](https://github.com/Leenday/support_megatron_mk1/issues/11) | Validation and retry | 2026-10-27 | 2026-10-31 | Roman | ✅ |
| [#12](https://github.com/Leenday/support_megatron_mk1/issues/12) | Evaluation script and TF-IDF baseline | 2026-10-27 | 2026-11-04 | Daniil | ✅ |
| [#13](https://github.com/Leenday/support_megatron_mk1/issues/13) | CLI: text in, JSON ticket out | 2026-10-29 | 2026-11-02 | Denis | ✅ |
| [#14](https://github.com/Leenday/support_megatron_mk1/issues/14) | Model comparison and results table | 2026-11-02 | 2026-11-06 | Denis | ✅ |
| [#28](https://github.com/Leenday/support_megatron_mk1/issues/28) | Quality gates: type checking, dependency check, PR title check | 2026-10-28 | 2026-10-30 | Denis | ✅ |
| [#31](https://github.com/Leenday/support_megatron_mk1/issues/31) | Generalize for other domains and datasets | 2026-10-29 | 2026-11-01 | Denis | ✅ |
| [#15](https://github.com/Leenday/support_megatron_mk1/issues/15) | Django project, data models, roles and load-aware routing | 2026-11-07 | 2026-11-11 | Denis | ✅ |
| [#16](https://github.com/Leenday/support_megatron_mk1/issues/16) | Django admin: users, roles, departments, all tickets | 2026-11-14 | 2026-11-18 | Roman | ✅ |
| [#17](https://github.com/Leenday/support_megatron_mk1/issues/17) | Open request form and status by link | 2026-11-12 | 2026-11-16 | Denis | ✅ |
| [#18](https://github.com/Leenday/support_megatron_mk1/issues/18) | Specialist dashboard: take tickets and change statuses | 2026-11-16 | 2026-11-24 | Denis | ✅ |
| [#23](https://github.com/Leenday/support_megatron_mk1/issues/23) | Translation RU <-> EN (if time allows) | — | backlog | Denis |  |
| [#19](https://github.com/Leenday/support_megatron_mk1/issues/19) | Iteration 2 testing | 2026-11-18 | 2026-11-20 | All | ✅ |
| [#20](https://github.com/Leenday/support_megatron_mk1/issues/20) | Voice input with Whisper (optional) | — | backlog | Denis |  |
| [#21](https://github.com/Leenday/support_megatron_mk1/issues/21) | Final metrics and report | 2026-12-01 | 2026-12-09 | All | ✅ |
| [#22](https://github.com/Leenday/support_megatron_mk1/issues/22) | Final presentation | 2026-12-04 | 2026-12-09 | All | ✅ |
| [#42](https://github.com/Leenday/support_megatron_mk1/issues/42) | JSON API with OpenAPI (Swagger) docs | 2026-11-10 | 2026-11-13 | Denis | ✅ |
| [#43](https://github.com/Leenday/support_megatron_mk1/issues/43) | Measure triage time: manual vs automatic | 2026-11-14 | 2026-11-21 | Denis | ✅ |
| [#44](https://github.com/Leenday/support_megatron_mk1/issues/44) | Local models on a GPU | 2026-11-17 | 2026-11-25 | Daniil | ✅ |
| [#45](https://github.com/Leenday/support_megatron_mk1/issues/45) | Design note: split a request across departments | 2026-11-20 | 2026-11-22 | Denis | ✅ |
| [#34](https://github.com/Leenday/support_megatron_mk1/issues/34) | Systems vocabulary: a normalised 'system' next to free-text 'where' | 2026-11-21 | 2026-11-25 | Denis | ✅ |
| [#35](https://github.com/Leenday/support_megatron_mk1/issues/35) | Rule-based check and extraction of identifiers and dates | 2026-11-19 | 2026-11-21 | Denis | ✅ |
| [#36](https://github.com/Leenday/support_megatron_mk1/issues/36) | Fact-check ticket claims against the request (if time allows) | — | backlog | Denis |  |
| [#57](https://github.com/Leenday/support_megatron_mk1/issues/57) | Systems vocabulary from specialists' answers, approved by a Validator | 2026-11-14 | 2026-11-20 | Denis | ✅ |
| [#67](https://github.com/Leenday/support_megatron_mk1/issues/67) | Department accuracy: "when to choose" descriptions and similar closed tickets as examples | 2026-11-20 | 2026-11-24 | Denis | ✅ |
| [#70](https://github.com/Leenday/support_megatron_mk1/issues/70) | Valid system ids for names in Cyrillic | 2026-11-23 | 2026-11-23 | Denis | ✅ |
| [#73](https://github.com/Leenday/support_megatron_mk1/issues/73) | Abstain from routing when unsure: exit token and a classifier on the history | 2026-11-23 | 2026-11-24 | Denis | ✅ |
| [#77](https://github.com/Leenday/support_megatron_mk1/issues/77) | Admin panel improvements | 2026-11-25 | 2026-11-27 | Roman | ✅ |
| [#79](https://github.com/Leenday/support_megatron_mk1/issues/79) | Release v0.3.0 | 2026-11-27 | 2026-11-29 | Denis | ✅ |
| [#82](https://github.com/Leenday/support_megatron_mk1/issues/82) | Guardrails measured both ways: prompt injection and a poisoned example | 2026-11-28 | 2026-11-29 | Denis | ✅ |
| [#83](https://github.com/Leenday/support_megatron_mk1/issues/83) | Health check: database and model backend | 2026-11-29 | 2026-11-29 | Denis | ✅ |
| [#90](https://github.com/Leenday/support_megatron_mk1/issues/90) | Release v0.4.0 | 2026-12-10 | 2026-12-11 | Denis | ✅ |

## Stages

| Stage | Due | Result |
|---|---|---|
| 0 · Initiation and methods review | 2026-10-16 | Idea, first presentation, methods review, impact map, calendar plan. |
| 1 · Console MVP | 2026-11-06 | Iteration 1: console app, text in -> JSON ticket out; test set and model comparison. |
| 2 · Service | 2026-11-13 | Iteration 2: Django service with an open request form (no account for requesters) and two staff roles (specialist, admin): JSON API with OpenAPI docs, request form, specialist dashboard with statuses, load-aware routing from the database. Report on 2026-11-13; the extended admin panel (#16), the testing rerun with the v0.2.0 release (#19) and the triage-time measurement (#43) moved to iteration 3. |
| 3 · Validation | 2026-11-27 | Iteration 3 (2026-11-14 – 2026-11-27), report on 2026-11-27 and release v0.3.0: the extended admin panel (#16, #77), release v0.2.0 (#19), the triage-time measurement (#43), the systems vocabulary grown from specialists' answers and approved by a Validator (#57), department accuracy with "when to choose" descriptions and similar solved tickets as examples (#67), abstaining from routing when the model and a classifier on the confirmed history disagree (#73), local models on a GPU (#44), a design note on splitting a request by department (#45). RU/EN translation (#23) moved to the backlog. |
| 4 · Final | 2026-12-09 | Final iteration (2026-11-28 – 2026-12-09) and release v0.4.0: guardrails measured both ways with a synthetic attack set and one poisoned example (#82), a health check of the database and the model server (#83), the final evaluation run (#21), rehearsals on 2026-12-04 and the final defence with a live demo on 2026-12-09, moved from 2026-12-11 (#22), and the final report. Voice input (#20) and fact-check of ticket claims (#36) moved to the backlog. |

*Dates after 2026-10-16 were planned and shifted as noted; iteration 2 was reported on 2026-11-13; iteration 3 was reported on 2026-11-27; the project was defended on 2026-12-09.*
