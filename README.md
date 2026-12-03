# FBT Meeter

Mixer de áudio original para Windows (7 entradas físicas + 3 virtuais, saídas A1–A7 e B1–B5), com VBAN, redução de ruído
por canal, ASIO, painel de macros (FBT Macro Botões) e painel mini.

## Instalador (Windows)

O instalador é gerado pelo GitHub Actions: **Actions → "Instalador Windows" → Run workflow**. Ao terminar, baixe o
artefato `FBTMeeter-instalador` (contém `FBTMeeter-Setup-<versão>.exe` e a versão portátil).

## Rodar pelo código

```
python -m pip install -r requirements.txt
pythonw FBTMeeter.pyw      # sem janela de console (ou: python -m fbtmeeter --app)
```

Requer Python 3.10+. Testes: `python -m pytest tests` (a parte de interface usa Playwright).

## Estrutura

- `fbtmeeter/` — o programa (motor de áudio, VBAN, servidor local e telas em `web/`)
- `installer/fbtmeeter.iss` e `fbtmeeter.spec` — instalador (Inno Setup) e empacotamento (PyInstaller)
- `.github/workflows/build-windows.yml` — gera o instalador no GitHub
