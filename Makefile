.PHONY: demo
demo:
	PYTHONPATH=. uv run --locked python tests/ui_fixture.py --demo
