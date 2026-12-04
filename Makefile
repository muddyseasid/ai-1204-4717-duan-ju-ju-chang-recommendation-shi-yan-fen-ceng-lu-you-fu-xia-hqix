.PHONY: test demo degraded serve clean

test:
	PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

demo:
	PYTHONPATH=src python3 -m shortplay_ab_gate.cli demo

degraded:
	PYTHONPATH=src python3 -m shortplay_ab_gate.cli degraded

serve:
	PYTHONPATH=src python3 -m shortplay_ab_gate.server --host 0.0.0.0 --port 8000

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} +
	rm -rf data/*.sqlite3*
