PYTHON ?= python3
.PHONY: build
build:
	$(PYTHON) -I pi32v2_emu/_build.py

.PHONY: check demo-cpu
check: build
	$(PYTHON) -I tests/run.py

demo-cpu:
	$(PYTHON) -I examples/cpu.py

.PHONY: demo-routine
demo-routine:
	$(PYTHON) -I examples/routine.py
