# PControl

Controle o seu PC com Windows pelo celular Android, em casa ou de qualquer lugar.

- **Tela ao vivo com som:** vídeo em até 120 fps e com pouco atraso, que se ajusta sozinho à sua internet.
- **Mouse e teclado:** touchpad, toque direto, teclado do celular e teclas de jogo.
- **Controle de Xbox:** na tela do celular ou com um controle Bluetooth/USB ligado nele.
- **Apps e jogos:** abre programas, jogos da Steam e favoritos.
- **YouTube, volume e mídia**, **bloquear/desligar/reiniciar**, **arquivos** e **gerenciador de tarefas**.

Em casa, funciona pelo Wi-Fi. Fora de casa, funciona pelo **Tailscale**, uma rede privada e gratuita entre o seu celular e o seu PC. Nada fica aberto na internet.

---

## Do que você precisa

| | |
|---|---|
| **PC** | Windows 10 ou 11 e [Python 3.11 ou mais novo](https://www.python.org/downloads/). Ao instalar o Python, marque *"Add python.exe to PATH"*. |
| **Placa de vídeo** | **AMD** para o vídeo rápido, porque ele usa o codificador de vídeo do driver da AMD. Sem placa AMD, a tela funciona no modo *Compatível* (imagens), que é mais lento. |
| **Celular** | Android 8 ou mais novo. No iPhone dá para usar pelo navegador, mas sem vídeo rápido, som e controle físico. |

---

## Instalação (só uma vez)

### 1. No PC

1. Baixe o projeto. Use o botão verde **Code → Download ZIP** e extraia, ou rode:
   ```
   git clone https://github.com/hugosantanadev/Pcontrol.git
   ```
2. Na pasta do projeto, dê dois cliques em **`configurar.bat`**. Ele faz o seguinte:
   1. instala tudo o que é necessário;
   2. pede a **senha** que o celular vai usar (você escolhe);
   3. faz o PControl **abrir sozinho** quando você entra no Windows;
   4. libera o PControl no Firewall (o Windows pede permissão de administrador);
   5. abre uma página com **QR codes** para o celular.

### 2. No celular

1. Escaneie o QR code **"Baixe o app"** e instale o `PControl.apk`. O APK também está na página de [Releases](https://github.com/hugosantanadev/Pcontrol/releases/latest).
   - O Android vai pedir para permitir *"instalar apps desconhecidos"*: permita para o navegador.
   - O Play Protect pode avisar que o app é desconhecido, porque ele não vem da Play Store. Toque em *Instalar mesmo assim*.
2. Abra o PControl. No Wi-Fi de casa ele **acha o PC sozinho**. Toque no PC e entre com a senha.

> Para atualizar o app, instale o APK novo por cima do antigo. Use a **versão 1.3 ou mais nova**: só ela tem som, vídeo rápido e controle físico.
>
> **iPhone:** não existe app. Abra no Safari o endereço do QR code "Wi-Fi de casa" e use *Compartilhar → Adicionar à Tela de Início*.

### 3. Para usar fora de casa (Tailscale)

1. Instale o [Tailscale](https://tailscale.com/download) **no PC e no celular** e entre com a **mesma conta** nos dois.
2. **No PC:** clique no ícone do Tailscale perto do relógio e ative **"Run unattended"**. Assim ele conecta assim que o PC liga, mesmo antes de você entrar no Windows.
3. **No celular**, deixe o Tailscale sempre ligado:
   - *Configurações → Rede e internet → VPN →* ⚙ do Tailscale → ative **"VPN sempre ativa"**. Não ative *"Bloquear conexões sem VPN"*.
   - Em celulares Xiaomi/Redmi/Poco, também vá em *Apps → Tailscale → Economia de bateria → Sem restrições*. Sem isso o sistema fecha o Tailscale em segundo plano.
4. **Em casa, abra o PControl uma vez.** Ele aprende o endereço do Tailscale sozinho.

Depois disso, basta abrir o PControl fora de casa. Ele tenta o Wi-Fi primeiro e, se não achar o PC, vai pelo Tailscale automaticamente.

---

## Uso no dia a dia

- O PControl abre sozinho **quando você entra na sua conta do Windows**. Se o Windows pede senha ou PIN ao ligar, ele só começa depois do login.
  - Para não precisar entrar, dá para ativar o **login automático** do Windows (pelo `netplwiz` ou pelo programa *Autologon* da Microsoft).
  - Atenção: com o login automático, qualquer pessoa que ligar o PC entra direto na sua conta.
- A opção **"Manter o PC acordado"** (aba *Controles*) vem ligada, para o PC não suspender e sumir do alcance.
- Não dá para **ligar** um PC desligado pelo celular.

---

## O que dá para fazer

### Aba Tela

**Mouse**
- **Touchpad:**
  - arraste 1 dedo para mover;
  - toque para clicar e toque duas vezes para clique duplo;
  - toque e logo arraste para segurar e arrastar;
  - **2 dedos** rolam; toque com 2 dedos é clique direito.
- **Toque direto:** toque exatamente onde quer clicar; segure para clique direito.
- **Lupa (+/−):** zoom; a imagem acompanha o mouse.

**Teclado e jogos**
- **⌨ Teclado:** digite no campo e o texto vai para o PC como **teclas de verdade**, então funciona também dentro de jogos. Acentos e emoji funcionam. Também tem Ctrl, Alt, Shift, Win, setas e atalhos (copiar, colar, Alt+Tab, Alt+F4…).
- **Teclas de jogo:** botões sobre a imagem que ficam **apertados enquanto o dedo segura** (W A S D, Espaço, Shift…), vários ao mesmo tempo. A lista de teclas pode ser trocada na ⚙.
- **🎮 Controle de Xbox:**
  - aparece no PC como um controle de Xbox (analógicos, D-pad, A/B/X/Y, LB/RB, LT/RT, Start/Back);
  - use os botões na tela ou ligue um **controle físico** (Bluetooth ou USB) no celular: ele vira o controle do PC, com **vibração**;
  - precisa do driver gratuito **ViGEmBus**, que o `configurar.bat` instala (o instalador dele abre na primeira vez).

**Tela cheia:** esconde todas as barras, e um botão no canto sai dela. Deite o celular para a imagem ficar maior.

**⚙ Imagem da tela** (as opções mudam conforme o modo):

| Opção | O que faz |
|---|---|
| **Internet: Boa / Ruim** | *Boa*: qualidade máxima, ajustada sozinha à rede. *Ruim*: até 6 Mbps, 720p e som mais leve. Use *Ruim* no 4G, fora de casa ou se a imagem travar. |
| **Modo da tela** | *Rápido (vídeo)*: H.264 pela placa de vídeo, com som. *Compatível (imagens)*: para quando o vídeo rápido não funciona. |
| **Som no celular** | Liga ou desliga o som do PC no celular (só no modo Rápido). |
| **Quadros por segundo** | 30, 60, 90 ou 120, até o máximo da tela do seu celular. |
| **Ajuste da imagem** | *Ajustar*: a tela inteira, com faixas pretas. *Preencher*: cobre o celular todo, corta as bordas e acompanha o mouse. *Esticar*: cobre tudo, distorcendo a imagem. |
| **Velocidade do touchpad** | Lenta, Normal, Rápida ou Muito rápida. |
| **Botões do mouse na tela cheia** | Mostra botões de clique flutuantes na tela cheia. |
| **Teclas de jogo** | A lista de teclas, separadas por espaço (aparece com as teclas de jogo ligadas). |
| **Controle** | Tamanho, transparência e vibração (aparecem com o controle ligado). |
| **Monitor** | Qual tela mostrar, se o PC tiver mais de uma. |

### Aba Apps
- **Abertos agora:** toque para mostrar, minimizar ou fechar.
- **Jogos da Steam** com capa e **todos os apps** do menu Iniciar. Toque e ele abre no PC.
- **Favoritos:** qualquer arquivo vira favorito pela aba *Arquivos → Fixar em Apps*, por exemplo o `.exe` de um jogo. Ele abre **na pasta onde está**, como um clique duplo.

### Aba YouTube
- Pesquise ou cole um link e toque no vídeo: ele toca no navegador do PC.
- Embaixo ficam os controles: anterior, −10 s, play/pausa, +10 s, próximo, mudo e tela cheia.
- No app do YouTube do celular, **Compartilhar → PControl** toca o vídeo direto no PC.

### Aba Controles
- Volume e play/pausa.
- **Digitar ou colar texto** no PC e pegar o que está copiado no PC.
- Abrir um link.
- **Bloquear, desligar a tela, suspender, reiniciar e desligar**; dá para agendar e cancelar.
- Desempenho e gerenciador de tarefas.

### Aba Arquivos
- Navegue pelas pastas do PC.
- **Envie** arquivos do celular para o PC e **baixe** do PC.
- Veja fotos, vídeos e textos.
- Abra no PC, renomeie ou mande para a Lixeira.

---

## Jogos com ainda menos atraso: Sunshine + Moonlight (opcional)

O modo Rápido do PControl já dá para jogar. Se você quiser ainda menos atraso, ou não tiver placa AMD, use o **Sunshine** no PC e o **Moonlight** no celular. Os dois são gratuitos e de código aberto.

1. No PC, instale o Sunshine pela [página oficial](https://github.com/LizardByte/Sunshine/releases/latest), arquivo `Sunshine-Windows-AMD64-installer.msi`. Ele passa a abrir junto com o Windows.
2. Abra `https://localhost:47990` no PC e crie um usuário e uma senha. O navegador avisa que a conexão não é segura, porque o certificado é do próprio Sunshine: continue assim mesmo.
3. No celular, instale o **Moonlight** pela Play Store, abra e toque no seu PC. Digite o PIN de 4 números que aparecer na aba **PIN** da página do Sunshine.
4. **Fora de casa:** no Moonlight, toque no **+** e digite o IP do Tailscale do PC (100.x.x.x).

Depois disso, a aba **Apps** do PControl ganha o botão **Jogar no Moonlight**.

Configurações recomendadas no Moonlight:
- 1080p, com 120 fps no Wi-Fi de casa ou 60 no 4G;
- codec HEVC (H.265);
- *frame pacing* em menor latência.

Use o Wi-Fi de 5 GHz, se o roteador tiver. Não deixe o Parsec conectado ao mesmo tempo: ele muda a resolução do monitor.

---

## Limites do Windows

- **Tela de bloqueio e avisos de administrador (UAC):** o Windows não deixa nenhum programa comum ver ou clicar neles. Se o PC for bloqueado à distância, só desbloqueia quem estiver na frente dele.
- **Janelas abertas como administrador** não recebem cliques do PControl.
- Alguns **jogos em tela cheia exclusiva** aparecem pretos. Use o modo *janela sem borda* do jogo.
- Os controles do YouTube vão para a janela que está na frente no PC, normalmente o navegador que abriu o vídeo.

---

## Segurança

- Só entra quem tem a senha. Cada aparelho fica conectado por até 90 dias; para desconectar um, use *Controles → Sair deste aparelho*.
- O PControl só aceita conexões da **rede local** e do **Tailscale**. Nada fica aberto na internet.
- **Para trocar a senha**, abra `tools\senha.pyw` ou rode o comando abaixo. Trocar a senha desconecta todos os aparelhos.
  ```
  .venv\Scripts\python.exe server.py --senha
  ```
- **Para aceitar conexões só pelo Tailscale**, nunca pelo Wi-Fi: no `config.json`, mude `"allow_lan": true` para `false` e reinicie o PControl.

---

## Problemas comuns

| Problema | O que fazer |
|---|---|
| **O app não acha o PC** | O PC está ligado e com alguém logado? O celular está no mesmo Wi-Fi? No PC, abra `http://localhost:8765/conectar`, veja o endereço e digite no app (⚙ → *Conectar*). |
| **Fora de casa não conecta** | O Tailscale está ligado no celular e no PC, com a mesma conta? Você abriu o PControl em casa pelo menos uma vez depois de instalar o Tailscale? |
| **Imagem travando ou atrasada** | ⚙ → **Internet: Ruim**. Em casa, prefira o Wi-Fi de 5 GHz. |
| **Sem som** | Precisa do app 1.3 ou mais novo e do modo Rápido (⚙ → *Som no celular: Ligado*). O som transmitido é o que está tocando no PC. |
| **Controle não aparece no jogo** | Falta o driver ViGEmBus: rode o `configurar.bat` de novo. |
| **"Vídeo rápido indisponível"** | O PC precisa de placa AMD com driver atualizado. Enquanto isso, a tela usa o modo Compatível. |

---

## Arquivos do projeto

| Arquivo | Para que serve |
|---|---|
| `configurar.bat` | Instala, define a senha, coloca para abrir com o Windows e libera no Firewall |
| `iniciar.bat` | Roda com uma janela aberta, bom para ver erros |
| `parar.bat` | Para o PControl que está rodando escondido |
| `pcontrol.log` | Registro de quando ele roda escondido |
| `config.json` | Configurações (porta, Wi-Fi permitido, favoritos); criado pelo `configurar.bat` |
| `tools\senha.pyw` | Janela para trocar a senha; para e religa o PControl |
| `tools\startup.ps1 -Remove` | Tira o PControl da inicialização do Windows |
| `android\build.bat` | Recompila o APK (precisa do Android Studio) |
| `tests\` | Testes automáticos: `.venv\Scripts\python -m unittest discover tests` |

### Como funciona por dentro

```
PC (Python)                                             Celular (Android)
tela ─ captura na placa de vídeo (DXGI) ─ H.264 (AMD AMF)
som  ─ captura do Windows (WASAPI) ─ Opus 10 ms           decodificador de hardware ─ tela
         └──────── WebSocket /ws/video (com login) ───────► buffer de som adaptativo ─ alto-falante
mouse, teclado, controle virtual (ViGEmBus) ◄──────────── toques, teclas e controle físico
```

- A imagem não sai da placa de vídeo entre a captura e a codificação.
- O PC mede quanto tempo cada quadro espera na rede e ajusta a qualidade e a resolução (1080p, 720p ou 540p) para essa espera ficar perto de zero.
