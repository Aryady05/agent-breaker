.PHONY: install up demo verify test clean

install:
	pip install fastapi uvicorn httpx pydantic pyyaml pytest
	cd dashboard && npm install

up:
	@echo "Starting AgentBreaker Gateway (:8000) and Mission Control UI (:5173)..."
	@trap 'kill 0' EXIT; \
	uvicorn gateway.main:app --host 0.0.0.0 --port 8000 & \
	(cd dashboard && npm run dev -- --host 0.0.0.0 --port 5173)

demo:
	python -m simulator.run_suite
	python -m gateway.ledger --verify

verify:
	python -m gateway.ledger --verify

test:
	pytest -v

clean:
	rm -f data/*.db data/*.db-wal data/*.db-shm
