.PHONY: test-db seed demo gate clean-clone-test secrets eval eval-full eval-full-real lint test typecheck verify contract-update up migrate up-obs up-llm llm-pull down clean urls doctor status

lint:
	uv run ruff check . && uv run ruff format --check .

typecheck:
	uv run mypy --strict src

test:
	uv run pytest -q

# DB-backed tests with a throwaway Redis (needs a local TEST_DATABASE_URL); see docs/runbook.md
test-db:
	./scripts/test_db.sh $(ARGS)

verify:
	uv run ruff check . && uv run pytest -q

eval:
	uv run python -m evals.run --suite smoke

# full suite, fake-extractive only (deterministic, no model call) -> evals/results/full/
eval-full:
	uv run python -m evals.run --suite full

# one real Ollama model (slow, needs the llm profile up): make eval-full-real MODEL=qwen
eval-full-real:
	uv run python -m evals.run --suite full --provider real --model $(MODEL)

contract-update:
	uv run python scripts/contract_update.py

# --- local stack (Compose v2). Reads .env if present; ports and BIND_ADDR come from env.
# writes the gitignored dev-only secret files (owner DSN for the dbadmin service); idempotent
secrets:
	@./scripts/gen_dev_secrets.sh

up: secrets
	@PROVIDER=$${PROVIDER:-fake} docker compose up -d --build --wait --wait-timeout $${UP_WAIT_TIMEOUT:-900} \
	  || { echo "make up: a service was not healthy in time. It may still be starting (cold MLflow or a loaded host). Check 'docker compose ps' and 'make urls', or re-run 'make up' to wait again."; exit 1; }
	@./scripts/urls.sh

# applies the schema as the owner role (local Postgres only); the app connects as rag_svc
migrate:
	@./scripts/migrate.sh

# schema, role_labels, then the synthetic corpus into a committed index version (idempotent).
# Local stack only; dev-only default passwords come from compose.yaml / .env. See docs/running.md.
seed:
	@./scripts/seed.sh

# scripted walkthrough against the running stack (fake-extractive mode by default)
demo:
	@./scripts/demo.sh

# the eval gate locally: smoke suite, then the threshold check
gate: eval
	uv run python -m evals.check

# clone to a temp dir, then doctor, up, seed, demo, URL checks, down (see docs/running.md)
clean-clone-test:
	@./scripts/clean_clone_test.sh

up-obs: secrets
	@./scripts/bootstrap-env.sh
	PROVIDER=$${PROVIDER:-fake} docker compose --profile obs up -d --build --wait

up-llm: llm-pull

# starts Ollama and pulls every model_id in config/models.yaml (ollama-pull exits 0 when done)
llm-pull:
	PROVIDER=$${PROVIDER:-fake} docker compose --profile llm up -d --wait ollama
	docker compose --profile llm --profile llm-pull run --rm ollama-pull
	-uv run python -m rag_platform.llm.warmup

down:
	docker compose --profile llm --profile obs down

# removes containers AND named volumes (database, models, dashboards state)
clean:
	docker compose --profile llm --profile obs down --volumes --remove-orphans

urls:
	@./scripts/urls.sh

doctor:
	@./scripts/doctor.sh

status:
	python scripts/status_doc.py --write
