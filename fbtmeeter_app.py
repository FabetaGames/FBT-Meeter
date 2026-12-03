"""Entrada do executável (PyInstaller): sempre em janela própria."""
import sys

from fbtmeeter.__main__ import main

if __name__ == "__main__":
    sys.exit(main(app_default=True))
