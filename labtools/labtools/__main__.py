# Files Agent HQ passes in the environment (an instance run from its UI) are written out
# before anything reads its settings: see materialize.py.
from .materialize import materialize

materialize()

from .server import main  # noqa: E402

main()
