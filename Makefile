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

.PHONY: demo-machine
demo-machine:
	$(PYTHON) -I examples/machine.py

.PHONY: demo-mini
demo-mini:
	$(PYTHON) -I examples/mini.py

.PHONY: dist check-dist
dist:
	$(PYTHON) -I preview.py

check-dist:
	$(PYTHON) -I preview.py --check

.PHONY: check-compiled
check-compiled: export PI32V2_LLVM := $(PI32V2_LLVM)
check-compiled:
	$(PYTHON) -I examples/compiled.py

.PHONY: demo-trace
demo-trace:
	$(PYTHON) -I examples/trace.py

.PHONY: viewer
viewer:
	$(PYTHON) -m pi32v2_emu.viewer_mini
