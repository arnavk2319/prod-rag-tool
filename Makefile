.PHONY: seed eval eval-full eval-full-real lint test typecheck verify contract-update up migrate up-obs up-llm llm-pull down clean urls doctor status

lint:
	uv run ruff check . && uv run ruff format --check .

typecheck:
	uv run mypy --strict src

test:
	uv run pytest -q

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
up:
	PROVIDER=$${PROVIDER:-fake} docker compose up -d --build --wait

# applies the schema as the owner role (local Postgres only); the app connects as rag_svc
migrate:
	@./scripts/migrate.sh

# role_labels + seeded users (bank-a, bank-b). Needs SEED_DATABASE_URL (owner role) and, outside
# local dev, SEED_USER_PASSWORD. See docs/auth.md.
seed:
	uv run python -m rag_platform.auth.seed

up-obs:
	@./scripts/bootstrap-env.sh
	PROVIDER=$${PROVIDER:-fake} docker compose --profile obs up -d --build --wait

up-llm: llm-pull

# starts Ollama and pulls every model_id in config/models.yaml (ollama-pull exits 0 when done)
llm-pull:
	PROVIDER=$${PROVIDER:-fake} docker compose --profile llm up -d --wait ollama
	docker compose --profile llm run --rm ollama-pull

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
