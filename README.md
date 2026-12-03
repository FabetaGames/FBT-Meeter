# FBT Meeter

Mixer de áudio multi-entrada para Windows (também roda em Linux e macOS), inspirado no conceito do Voicemeeter
Potato. Interface própria: faders em dB, medidores segmentados, botões A/B de roteamento ao lado de cada fader,
knobs de balanço e EQ. **Código 100% original**: nada do Voicemeeter foi copiado (só a documentação dele foi
lida como referência de recursos). O VBAN usa o protocolo aberto publicado pela VB-Audio.

## O que tem

- **7 entradas físicas** (HW1–HW7) e **3 virtuais** (V1–V3, para áudio de um cabo virtual).
- **12 saídas**: A1–A7 (fones, caixas) e B1–B5 (para alimentar outros programas via cabo virtual).
- Por entrada: dispositivo, **canais L/R da placa**, fader (−60 a +12 dB), mute, solo, mono, balanço, EQ de 3
  bandas, **Comp, Gate e Denoiser (supressão de ruído)**, medidor e roteamento livre para qualquer saída.
- Por saída: dispositivo, **canais L/R**, fader, mute, medidor e indicador de clipping.
- **Rede (VBAN)** entre PCs, com descoberta automática do outro PC pelo **nome do stream**.
- **3 canais por vez** com rolagem lateral (ou 2, 4, 5, todos, no seletor "Mostrar"), nas entradas e nas saídas.
- Presets; a sessão anterior é restaurada sozinha. Janela própria; fechar a janela encerra o programa.
- **Sem janela de console** ao abrir.

## Instalar no Windows

### Opção 1: gerar o instalador (recomendado)
Precisa do Python 3.10+ (python.org, marcando "Add python.exe to PATH") apenas para **gerar** o instalador.

1. Duplo clique em **`construir_instalador.bat`**. Ele instala o que falta, gera o aplicativo (PyInstaller, alguns
   minutos) e cria em `dist_installer\`: `FBTMeeter-Setup-1.0.0.exe` (atalho no Menu Iniciar + desinstalador) e
   `FBTMeeter-portatil.zip` (roda de qualquer pasta).
2. O instalador usa o **Inno Setup** (gratuito). Se não estiver instalado, o script oferece instalar pelo winget;
   se recusar, você ainda recebe a versão portátil.
3. Instale e abra pelo Menu Iniciar. O Python não é necessário para usar o app.

Sem nada instalado no seu PC: envie esta pasta para um repositório no GitHub e rode
*Actions → Instalador Windows → Run workflow*.

### Opção 2: rodar direto, sem instalar
Duplo clique em **`FBT Meeter.vbs`**: abre **sem nenhuma janela preta**. Na primeira vez (faltam bibliotecas) ele
chama o `iniciar.bat`, que instala o necessário e abre o programa (o `.bat` também abre sem console, via
`pythonw`). Se algo falhar ao abrir, o motivo fica em `C:\Users\SEU_USUARIO\.fbtmeeter\fbtmeeter.log`.

**Sem Python instalado?** Não precisa instalar nada: o `iniciar.bat` baixa sozinho uma cópia portátil do Python (~30 MB,
da python.org) para a pasta `runtime` ao lado do programa e instala as bibliotecas lá. Só acontece na primeira vez e
precisa de internet. Para remover, apague a pasta `runtime`. (Esse caminho não foi testado no Windows.)

## Menos atraso (latência) sem som robótico

**WDM-KS tem menos atraso?** Em teoria pode ter, mas no seu dispositivo USB ele falha (erro `-9999 ...
usbTerminalGUID`), por isso não é oferecido. O que realmente baixa o atraso:

1. **Seletor "Latência"** (topo): blocos de 128/256/512/1024 amostras (≈ 2,7 / 5,3 / 10,7 / 21 ms por bloco a
   48 kHz). Comece em 256; se estalar, suba. O topo mostra a latência estimada e as "falhas de buffer".
2. **Exclusivo (WASAPI)**: o programa fala direto com a placa, sem a mistura do Windows. Menos atraso, mas
   nenhum outro programa usa aquela placa. Se a placa estiver ocupada, volta ao modo compartilhado sozinho.
3. **ASIO** (quando a sua interface tem driver ASIO): normalmente o menor atraso. O tamanho do buffer é o do
   painel do driver (o seletor de latência não vale para ASIO).

**Som robótico / picotado:** vem de relógios diferentes entre placas/PCs e de jitter da rede. O programa corrige
sozinho: mantém um pequeno colchão de áudio e ajusta a velocidade de leitura em frações de 1% (inaudível) em
vez de cortar/repetir amostras; se faltar áudio, faz um fade, espera encher e aumenta o colchão; depois de um
tempo estável, reduz de novo. No VBAN também há compensação de pacotes perdidos, descarte de atrasados e
ressincronização se o outro PC reiniciar. Contadores de perdas aparecem no topo.

## Canais L/R da interface de áudio e ASIO

Em cada entrada e saída, abaixo do dispositivo, escolha o **canal L** e o **canal R** (ex.: 5 e 6 de uma
interface de 8 canais; **L = R** vira fonte mono). Várias entradas/saídas podem usar a mesma placa com pares
diferentes. Dispositivos **[ASIO]** aparecem na lista (só no Windows, com o driver ASIO instalado); entrada e
saída da mesma placa ASIO são abertas num stream único (duplex), porque drivers ASIO normalmente não aceitam dois.
Para desligar o ASIO: `--no-asio`.

**ASIO4ALL v2 (ou outro driver ASIO) não aparece na lista?** Clique em **Diagnóstico** (topo): ele diz o motivo.
Os dois mais comuns: (1) o `sounddevice` instalado é antigo, e o ASIO só existe a partir da **0.5.1** (a 0.5.0 o
removeu): rode o `iniciar.bat`, que agora atualiza sozinho; (2) o driver ASIO não é da mesma "bitness" do Python
(Python de 64 bits só enxerga driver ASIO de 64 bits). Depois de instalar o driver, abra o painel dele uma vez e
reinicie o FBT Meeter. Com ASIO4ALL, os canais disponíveis dependem dos dispositivos que você marca no painel
dele.

**ASIO4ALL só atende UM programa por vez.** Se o Voicemeeter (ou outro programa) estiver usando o ASIO4ALL, o FBT
Meeter recebe "Unanticipated host error": **feche o Voicemeeter** antes de ligar o áudio no FBT Meeter (ou use
dispositivos diferentes em cada um). Exemplo: microfone no canal 2 do ASIO4ALL → escolha **L = 2 e R = 2**.
Se deixar os canais em "auto" e o microfone só tiver sinal num lado, o FBT Meeter espelha o lado vivo no outro.

**Taxa:** em **Auto** (padrão), o FBT Meeter acompanha a taxa do driver ASIO (o ASIO4ALL costuma estar em 44100 Hz);
sem ASIO, usa 48000. Dá para fixar em 44100/48000/88200/96000 no seletor **Taxa**. Se o ASIO recusar o buffer, ele
tenta automaticamente o buffer do painel do driver e depois 512 e 1024.

## ASIO4ALL com vários dispositivos ligados

Com os canais em **auto**, se o par 1/2 estiver mudo o programa abre todas as entradas do ASIO (até 8) e usa o
canal que tiver sinal; o card mostra "sinal detectado no canal N". Para fixar, escolha L/R manualmente.

## Se não entra áudio (microfone mudo)

O status de cada entrada avisa: **"o dispositivo não está entregando áudio"** (o Windows não está chamando o
programa: dispositivo errado/ocupado) ou **"sem sinal (silêncio absoluto)"** (chega áudio, mas zerado). O segundo é o
sintoma típico de **Configurações → Privacidade e segurança → Microfone**: ative "Acesso ao microfone" e
"Permitir que aplicativos da área de trabalho acessem o microfone". Confira também se a entrada está ligada a uma
saída (botões ▶A1…▶B5 ao lado do fader) e se a saída A1 tem um dispositivo escolhido. O botão **Diagnóstico** (ou o
`diagnostico.bat`) mostra dispositivos, contadores e motivos; copie e mande o texto se precisar de ajuda.

## Denoiser, Gate e Comp (por entrada)

- **Denoiser** (knob de 4 posições): OFF → 1 (leve, até 12 dB) → 2 (médio, até 24 dB) → 3 (forte, até 36 dB).
  Tem detecção de voz: quando você não está falando, o ruído cai direto até o limite do nível escolhido; quando fala, a
  voz passa (perde ~3 dB no nível 3 com voz alta).
- **Gate** (0–10): silencia a entrada quando o sinal fica abaixo do limiar (de -75 dB no começo da escala a -20 dB no
  10); mantém aberto 200 ms depois da fala. Complementa o Denoiser contra ruído de fundo nas pausas.
- **Comp** (0–10): compressor 4:1 com ganho de compensação automático; quanto mais alto, mais baixo o limiar.
- Ordem: Denoiser → Gate → Comp → mono → balanço → EQ → ganho.

**Isto não é o Krisp.** O SDK do Krisp é proprietário e só é liberado por contrato, então não pode ser embutido
aqui. É um filtro próprio (Wiener no domínio da frequência) que funciona bem com **ruído constante**: ventilador,
ar-condicionado, chiado do microfone, zumbido. **Não** separa a sua voz de outra pessoa falando ao fundo e
**não** tira ruídos súbitos (teclado, porta) como o Krisp, que usa redes neurais. Adiciona ~6,6 ms de atraso
no canal em que o Denoiser está ligado. Com tudo ligado em 10 entradas, o processamento usa cerca de 70% do tempo de
um bloco de 256 amostras num PC de teste de Linux; num PC fraco, aumente a Latência. Se você tem o app do Krisp instalado, dá para usar o microfone virtual dele como
dispositivo de uma entrada (não testado).

## Áudio pela rede (VBAN)

Em uma **entrada**, troque "Placa de som" por **VBAN (rede)** e digite o *nome do stream*. Em uma **saída**,
escolha **VBAN (rede)**, digite o nome e, se quiser, o IP ou nome do PC. **Deixe o PC vazio** para o programa
achar sozinho o outro PC pelo nome: todo FBT Meeter com uma entrada VBAN ativa anuncia na rede local "escuto o
stream X" (UDP 6981) e a saída que envia para X descobre o IP. Quem está anunciando aparece em **REDE · VBAN**.

- A descoberta é do FBT Meeter (entre dois FBT Meeter). Com outros programas VBAN informe o IP manualmente; o
  áudio segue o protocolo VBAN, mas **a compatibilidade com outros programas não foi testada**.
- Portas UDP 6980 (áudio) e 6981 (descoberta). O Windows pede para liberar o firewall: marque "Redes privadas".
- Enviado em PCM 16 bits estéreo; outras taxas e formatos são convertidos ao receber.
- UDP sem criptografia nem autenticação: só em rede de confiança. O broadcast normalmente não atravessa
  roteadores nem VPN: nesses casos informe o IP.

**Porta 6980 ocupada** (por exemplo, pelo VBAN do Voicemeeter no mesmo PC): o FBT Meeter usa sozinho outra porta livre
(6982–6999), mostra o aviso no status da entrada e a anuncia na descoberta automática, então o PC que envia (com o
campo do PC vazio) acha o destino e a porta certos. Se você informar o IP do PC à mão, informe também a porta que o
status mostrou.

**Lista automática e nome automático.** Ao escolher **VBAN (rede)** numa **saída**, ela recebe um nome gerado
(nome do PC + saída, ex.: `FABETA-A2`) que você pode editar. Numa **entrada** VBAN, a lista **"▼ detectados"** mostra os
streams que outros PCs com FBT Meeter anunciam (○) e os que já estão chegando, inclusive de outros programas VBAN
(●): escolha um e o envio começa sozinho. O painel REDE · VBAN mostra quem envia e quem ouve.

**Placa de som e VBAN na mesma saída.** No seletor de destino de cada saída há **Placa de som**, **VBAN (rede)** e
**Placa + VBAN**: com a última, o mesmo áudio sai pela placa escolhida e também é enviado pela rede.

**IP e porta.** O painel REDE · VBAN mostra o IP deste PC, a porta UDP em que ele recebe e, para cada outro PC, o IP e a
porta. O status de uma saída mostra para onde está enviando (`ok → 192.168.5.10:6980`) e o de uma entrada mostra a porta
em que escuta (`ok · porta UDP 6980`).

## Iniciar com o Windows e bandeja do sistema

Botão **Opções** no topo:

- **Iniciar com o Windows** – grava uma entrada em `HKCU\...\Run` (sem precisar de administrador).
- **Iniciar minimizado na bandeja** – no início do Windows o programa sobe sem abrir a janela (ícone na bandeja).
- **Fechar a janela minimiza para a bandeja** – o X só fecha a janela; o áudio continua rodando. Clique no ícone
  (ou *Abrir FBT Meeter*) para voltar; *Sair* (no ícone ou em Opções) encerra tudo.

**Restaurar padrões…** (com confirmação) volta entradas, saídas, latência, taxa e as opções ao original e desliga o
áudio; os presets salvos não são apagados.

A bandeja usa `pystray` e `Pillow` (já em `requirements.txt`). Se faltarem: `pip install pystray pillow`
(no Python portátil: `runtime\python.exe -m pip install pystray pillow`). Sem elas a opção fica desativada.

## Enviar uma entrada por VBAN e reiniciar

Na origem de cada entrada há **Placa + enviar VBAN**: a entrada continua vindo da placa de som e o mesmo áudio (já
com denoiser, gate, compressor, EQ, ganho e mute) também é enviado por VBAN. Nome (automático, editável), PC e porta
funcionam como nas saídas. Em **Opções** há **Reiniciar o programa** (libera o driver de áudio quando o ASIO trava).
**Sair** (bandeja ou Opções) também fecha a janela aberta.

## FBT Macro Botões

Botão **Macros** no topo abre uma janela pequena (pode ficar sempre à vista) com botões que você cria:

- **Ações** (cada botão pode ter várias, executadas em ordem): mutar/desmutar (entrada ou saída, alternar/ligar/
  desligar), **volume** (somar/diminuir dB ou definir), **ligar/desligar A1–A7 e B1–B5** para uma entrada, **escolher
  o dispositivo** de uma entrada/saída, **tocar/parar um áudio do PC numa saída** (mistura com o microfone; WAV
  direto, MP3/OGG/FLAC via `soundfile`, já em `requirements.txt`) e **reiniciar o programa**.
- **Atalhos de teclado globais** (funcionam com qualquer janela em foco; só no Windows): clique no campo Atalho e
  pressione as teclas. Letras e números precisam de Ctrl/Alt/Shift/Win junto; F1–F24 e teclado numérico podem ir
  sozinhos. Se o Windows recusar (outro programa usa o atalho), o botão mostra ⚠.
- **Editar, renomear e cor**: clique com o **botão direito** no botão (ou use Editar e clique nele). O botão fica vermelho quando está mudo/rota ligada e verde com áudio tocando.
- **Macros ativados** liga/desliga os atalhos. **Iniciar ativados** liga os atalhos ao abrir o programa; **Abrir esta
  janela ao iniciar** decide se a janela dos macros abre junto (visível) ou não (invisível: os atalhos funcionam, mas
  não há ícone extra na barra de tarefas; abra depois pelo botão Macros ou pela bandeja). As mesmas opções estão em
  Opções. O botão pisca ao ser acionado, inclusive por atalho. Cada botão pode ter uma cor. Para o programa continuar rodando sem janelas, use a bandeja (Opções).

## Receptor (PC que recebe o áudio)

Botão **Receptor** no topo: lista os áudios que outros PCs estão enviando (VBAN). Para cada um, escolha a saída de
áudio deste PC (ex.: um cabo virtual) e use essa saída como fonte no OBS. O programa usa uma entrada e uma saída A
livres da tela principal para isso; a aba escuta a rede sozinha (não precisa de nenhuma entrada em VBAN) e tem
botão ⟳ Atualizar; escolher "— não redirecionar —" libera as duas.

## Usar

Escolha os dispositivos, clique em **ÁUDIO DESLIGADO** para ligar. Fader/knob: arraste, roda do mouse ou setas;
duplo clique restaura o padrão; Shift = ajuste fino. Linha de comando (`python -m fbtmeeter ...`): `--app`,
`--no-app`, `--port`, `--block`, `--hw --virtual --a --b`, `--no-restore`, `--no-autostart`, `--no-asio`,
`--data-dir`, `--vban-port`, `--discovery-port`, `--no-discovery`. Dados (presets, sessão, log) em
`C:\Users\SEU_USUARIO\.fbtmeeter`.

Dicas: para entradas Virtuais e saídas B instale um cabo virtual de terceiros (ex.: VB-Cable) e escolha-o como
dispositivo. A API WDM-KS não é oferecida (falha em vários USB); sessões antigas que a usavam são migradas.
A janela usa o Microsoft Edge (vem no Windows 10/11) ou o Chrome em modo aplicativo.

## Limitações conhecidas (leia)

- **Nada disto foi testado no Windows, com placa de som real, com ASIO ou com dois PCs de verdade.** Foi feito e
  testado num ambiente Linux sem áudio: a lógica (roteamento, canais, buffer adaptativo, VBAN em loopback,
  ruído, interface num Chromium automatizado) tem testes automáticos, mas o ASIO/duplex/WASAPI exclusivo foram
  validados só com dispositivos simulados. `fbtmeeter.spec`, `installer\fbtmeeter.iss` e
  `construir_instalador.bat` nunca rodaram de verdade; se um passo falhar, a mensagem aparece na janela do `.bat`.
- Não há o EQ paramétrico de 6 bandas, compressor, gate, Intellipan, macros nem a API remota do Voicemeeter.
- O `.exe` fica com ~100 MB (NumPy e SciPy).

## Arquitetura

```
fbtmeeter/ring.py      ring buffer + leitor adaptativo (deriva de relógio, jitter, underrun)
fbtmeeter/dsp.py       ganho, balanço, mono, EQ, medidor
fbtmeeter/denoise.py   supressão de ruído (Wiener por STFT)
fbtmeeter/engine.py    entradas -> rings -> saídas; streams por dispositivo (compartilhados / duplex ASIO)
fbtmeeter/devices.py   dispositivos, canais, ASIO/WASAPI exclusivo (sounddevice/PortAudio)
fbtmeeter/vban.py      VBAN (UDP), perdas, reamostragem, descoberta por nome
fbtmeeter/app.py       janela própria, ciclo de vida, sessão automática
fbtmeeter/server.py    API HTTP local (127.0.0.1) + interface em fbtmeeter/web/
tests/                 python -m unittest discover -s tests -t .
```

Segurança: o servidor só escuta em `127.0.0.1`, rejeita `Host` diferente do local e exige o cabeçalho `X-FBT`
nos POSTs, para que páginas de terceiros abertas no navegador não controlem o mixer.
