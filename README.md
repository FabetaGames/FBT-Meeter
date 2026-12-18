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

## Áudio por programa e OBS (novo)

- **Entrada "Programa (áudio de um app)":** em qualquer entrada, escolha a origem *Programa* e selecione o aplicativo
  (Discord, jogo, player…). O áudio é capturado direto do programa (Windows 10 2004+/11), sem passar pela placa de som.
- **Cada linha separada para o OBS:** no PC que transmite, ligue cada entrada a uma saída A/B diferente (cada saída é um
  stream VBAN). No PC que recebe, abra **Receptor**, clique em **OBS: copiar link** na linha de cada áudio e cole numa
  **Fonte de Navegador** do OBS (marque “Controlar o áudio via OBS”). Cada áudio vira uma fonte com volume próprio.

## Estrutura

- `fbtmeeter/` — o programa (motor de áudio, VBAN, servidor local e telas em `web/`)
- `installer/fbtmeeter.iss` e `fbtmeeter.spec` — instalador (Inno Setup) e empacotamento (PyInstaller)
- `.github/workflows/build-windows.yml` — gera o instalador no GitHub
