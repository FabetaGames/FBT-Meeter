# Abre o FBT Meeter sem janela de console (duplo clique, ou pythonw FBTMeeter.pyw).
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fbtmeeter.__main__ import main  # noqa: E402

sys.exit(main(app_default=True))
