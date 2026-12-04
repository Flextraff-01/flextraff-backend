# Common tasks (T4). On Windows run the commands directly or use Git Bash.
.PHONY: install test lint run docker migrate-check

install:
	pip install -r requirements-dev.txt

test:
	pytest

lint:
	ruff check .

run:
	uvicorn main:app --reload --port 8001

docker:
	docker build -t flextraff-backend .

simulate:
	python scripts/edge_simulator.py --junction 1
