"""`python -m agentkit`: what parallel children run, installed or from a clone."""
from .cli import entry
from .parallel import restore_pythonpath

restore_pythonpath()  # the kit's clone is on sys.path now; sessions and gates must not inherit it
entry()
