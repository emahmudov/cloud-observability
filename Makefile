# Unikraft Cloud observability stack: common tasks.
COMPOSE ?= docker compose
PYTHON  ?= python3

.PHONY: up down logs check dashboards ps restart

up: dashboards ## Generate dashboards and start the stack
	$(COMPOSE) up -d

down: ## Stop the stack (named volumes are kept)
	$(COMPOSE) down

restart: ## Restart all services
	$(COMPOSE) restart

ps: ## Show service status
	$(COMPOSE) ps

logs: ## Follow the logs of all services
	$(COMPOSE) logs -f --tail=100

check: ## Readiness and data checks (prints no secrets)
	./scripts/check.sh

dashboards: ## Regenerate grafana/dashboards/*.json from dashboards/build_dashboards.py
	$(PYTHON) dashboards/build_dashboards.py
