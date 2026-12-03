"""Verifica (sem carregar o PortAudio) se as bibliotecas necessárias estão instaladas na versão certa.

Uso: python -m fbtmeeter.check   (código de saída 0 = tudo certo; 1 = falta instalar/atualizar)
O ASIO só existe no sounddevice >= 0.5.1 (a 0.5.0 removeu o ASIO; a 0.5.1 o trouxe de volta, opcional).
"""

from __future__ import annotations

import re
import sys
from importlib import metadata

MINIMUM = {"numpy": (1, 24, 0), "scipy": (1, 10, 0), "sounddevice": (0, 5, 1)}


def parse(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", version)[:3])


def problems() -> list[str]:
    out = []
    for name, need in MINIMUM.items():
        try:
            have = metadata.version(name)
        except metadata.PackageNotFoundError:
            out.append(f"{name}: não instalado")
            continue
        if parse(have) < need:
            out.append(f"{name} {have} é antigo (precisa >= {'.'.join(map(str, need))})")
    return out


def main() -> int:
    p = problems()
    for line in p:
        print(line)
    return 1 if p else 0


if __name__ == "__main__":
    sys.exit(main())
