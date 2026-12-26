import sys
sys.path.insert(0, 'sandbox/fab_smoke')
from hello import hello
assert hello() == 'hello from fab'
print('ok')
