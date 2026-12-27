# Run MicroPython unittest modules on the unix port: `micropython fab_unix_runner.py <test files>`.
# Installed to /usr/lib/micropython by esp32-micropython.sh and driven by fab-mpy-test.
# The project root (the working directory) and its lib/ are importable, as on the board.
# Exit status: 1 if any test failed or errored, or if no test ran at all.
import sys
import unittest

sys.path.insert(0, "lib")
sys.path.insert(0, ".")
ran = 0
bad = 0
for path in sys.argv[1:]:
    folder, _, filename = path.rpartition("/")
    sys.path.insert(0, folder or ".")
    try:
        module = __import__(filename[:-3])
        result = unittest.main(module)
        ran += result.testsRun
        bad += result.failuresNum + result.errorsNum
    except Exception as exc:  # an import error is a failed module, not a crashed run
        sys.print_exception(exc)
        bad += 1
    sys.path.pop(0)
print(f"fab: {ran} test(s) ran, {bad} failed")
sys.exit(1 if bad or not ran else 0)
