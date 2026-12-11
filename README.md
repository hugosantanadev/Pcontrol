# PControl

Controle o PC pelo celular: ver a tela ao vivo, usar como touchpad e teclado, abrir apps e jogos da Steam, tocar vídeos do YouTube, volume e mídia, desligar/reiniciar, arquivos e processos.

Funciona **no Wi-Fi de casa** e **de qualquer lugar** (pelo Tailscale, uma rede privada gratuita entre o seu celular e o seu PC).

**Precisa de:** Windows 10 ou 11, [Python 3.11 ou mais novo](https://www.python.org/downloads/) (marque *"Add python.exe to PATH"* ao instalar) e um celular Android.

---

## Instalar (uma vez só)

### 1. No PC

Baixe o projeto: botão verde **Code → Download ZIP** aqui no GitHub (depois extraia), ou:

```
git clone https://github.com/hugosantanadev/Pcontrol.git
```

Na pasta do projeto, dê dois cliques em **`configurar.bat`**. Ele:

1. instala o que precisa;
2. pede a **senha** que o celular vai usar para entrar (você escolhe);
3. coloca o PControl para **abrir sozinho junto com o Windows**;
4. libera o PControl no Firewall (o Windows vai pedir permissão de administrador);
5. abre uma página com **QR codes** para o celular.

### 2. No celular (Android)

1. Escaneie o QR code **"Baixe o app"** e instale o `PControl.apk` (ou baixe direto da página de [Releases](https://github.com/hugosantanadev/Pcontrol/releases/latest)). O Android vai pedir para permitir "instalar apps desconhecidos": permita para o navegador. Como o APK não vem da Play Store, o Play Protect pode avisar que o app é desconhecido: toque em *Instalar mesmo assim*.
2. Abra o PControl. No Wi-Fi de casa ele **acha o PC sozinho**. Toque no PC e entre com a senha.

Use o **app 1.3 ou mais novo** (som, vídeo rápido e controle físico). Para atualizar, instale o APK novo por cima.

> **iPhone:** não existe APK. Abra o endereço do QR code "Wi-Fi de casa" no Safari e use *Compartilhar → Adicionar à Tela de Início*.

### 3. Para usar fora de casa

1. Instale o **Tailscale** (https://tailscale.com/download) **no PC e no celular** e entre com a **mesma conta** nos dois.
2. No PC, no ícone do Tailscale perto do relógio, ative **"Run unattended"** (assim ele conecta mesmo antes de você entrar no Windows).
3. No celular, deixe o Tailscale sempre ligado: *Configurações → Rede e internet → VPN → Tailscale → **VPN sempre ativa*** (não ative "bloquear conexões sem VPN"). Em celulares Xiaomi, também tire a economia de bateria do app do Tailscale.
4. Em casa, abra o PControl uma vez: ele aprende o endereço do Tailscale sozinho.

Pronto: fora de casa, abra o PControl. Ele tenta o Wi-Fi primeiro e, se não achar, vai pelo Tailscale, sem você precisar fazer nada. Se a imagem travar, use **Internet: Ruim** na ⚙ da tela.

---

## Ligar o PC e já usar

- O PControl abre sozinho **quando você entra na sua conta do Windows**.
- Se o seu Windows pede senha ou PIN ao ligar, o PControl só começa depois que alguém entrar. Para não precisar disso, dá para ativar o **login automático** do Windows (pelo `netplwiz` ou pelo programa *Autologon* da Microsoft). Atenção: com isso, qualquer pessoa que ligar o PC entra direto na sua conta.
- A opção **"Manter o PC acordado"** (aba Controles) vem ligada para o PC não suspender sozinho e sumir do alcance.
- Ligar um PC **desligado** pelo celular não é possível por aqui.

---

## Como usar

### Tela
- **Vídeo ao vivo (modo Rápido):** H.264 pela placa de vídeo, até 120 fps, com **som do PC no celular** (app 1.3). Precisa de placa **AMD** (codificador AMF do driver); sem ela, ou no navegador, a tela usa o modo **Compatível (imagens)**. A qualidade se ajusta sozinha à rede.
- **Touchpad:** arraste 1 dedo para mover o mouse, toque para clicar, toque duas vezes para clique duplo, toque e logo em seguida arraste para segurar e arrastar. **2 dedos** rolam a página; toque com 2 dedos = clique direito.
- **Toque direto:** toque exatamente onde quer clicar. Segure para clique direito.
- **Lupa (+/−):** zoom; a imagem acompanha o mouse.
- **⚙ Imagem da tela:**
  - **Internet: Boa / Ruim**: use *Ruim* fora de casa, no 4G ou se a imagem travar (até 6 Mbps, 720p, som em 64 kbps).
  - **Modo da tela:** Rápido (vídeo) ou Compatível (imagens).
  - **Som no celular:** ligado ou desligado.
  - **Quadros por segundo:** 30, 60, 90 ou 120.
  - **Ajuste da imagem:** *Ajustar* (inteira, com faixas), *Preencher* (cobre a tela e segue o mouse) ou *Esticar*.
  - Velocidade do touchpad, botões do mouse na tela cheia e a lista das **teclas de jogo**.
- **⌨ Teclado:** toque no campo e digite: o texto vai para o PC como teclas de verdade (funciona em jogos), com acento e emoji. Tem Ctrl, Alt, Shift, Win, setas e atalhos (copiar, colar, Alt+Tab, Alt+F4…).
- **Teclas de jogo:** botões sobre a imagem que ficam apertados enquanto o dedo segura (W A S D, Espaço, Shift…), vários ao mesmo tempo.
- **Tela cheia:** esconde todas as barras; um botão no canto sai dela. Deite o celular para ter a tela do PC maior.
- **🎮 Controle:** controle de Xbox virtual no PC (analógicos, D-pad, A/B/X/Y, LB/RB, LT/RT, Start/Back). Use os botões na tela ou ligue um **controle físico** (Bluetooth/USB) no celular: ele vira o controle do PC, com vibração. Usa o driver gratuito ViGEmBus, que o `configurar.bat` instala junto (vai abrir o instalador dele na primeira vez).

### Apps
- **Abertos agora:** toque para mostrar, minimizar ou fechar.
- **Jogos da Steam** com capa, e **todos os apps** do menu Iniciar. Toque e ele abre no PC.
- **Favoritos:** qualquer arquivo (um `.exe` de jogo, por exemplo) vira favorito pela aba Arquivos → *Fixar em Apps*. Ele abre **na pasta onde está**, como se você tivesse clicado duas vezes nele.

### YouTube
- Pesquise ou cole um link e toque no vídeo: ele toca no navegador do PC.
- Embaixo fica o controle: anterior, −10 s, play/pausa, +10 s, próximo, mudo e tela cheia.
- No app do YouTube do celular: **Compartilhar → PControl** toca o vídeo direto no PC.

### Controles
Volume, play/pausa, **digitar ou colar texto** no PC, pegar o que está copiado no PC, abrir um link, **bloquear / desligar tela / suspender / reiniciar / desligar** (dá para agendar e cancelar), desempenho e gerenciador de tarefas.

### Arquivos
Navegue pelas pastas, **envie** arquivos do celular para o PC, **baixe** do PC, veja fotos, vídeos e textos, abra no PC, renomeie ou mande para a Lixeira.

---

## Jogar com pouco atraso (Sunshine + Moonlight)

O modo Rápido do PControl já dá para jogar. Se quiser ainda menos atraso (ou não tiver placa AMD), use o **Sunshine** no PC e o **Moonlight** no celular: os dois são gratuitos e de código aberto, transmitem até 120 fps usando a placa de vídeo, e o Moonlight tem **controle de videogame na tela**.

1. No PC, instale o Sunshine pela [página oficial](https://github.com/LizardByte/Sunshine/releases/latest) (arquivo `Sunshine-Windows-AMD64-installer.msi`). Ele abre sozinho junto com o Windows.
2. Abra `https://localhost:47990` no PC e crie o usuário e a senha do Sunshine. O navegador avisa que a conexão não é segura porque o certificado é do próprio Sunshine: continue mesmo assim.
3. No celular, instale o **Moonlight** pela Play Store, abra e toque no seu PC. Ele mostra um PIN de 4 números: digite na aba **PIN** da página do Sunshine.
4. Fora de casa: no Moonlight, toque no **+** e digite o IP do Tailscale do PC (100.x.x.x).

Depois disso, a aba **Apps** do PControl ganha o botão **Jogar no Moonlight**, que abre o seu PC direto no Moonlight (o link *Primeira vez?* ao lado repete estes passos).

**Para o menor atraso**, nas configurações do Moonlight: 1080p, 120 fps no Wi-Fi de casa (60 no 4G), codec HEVC (H.265), *frame pacing* na opção de menor latência e os **controles na tela** ligados. Se o roteador tiver Wi-Fi de 5 GHz, conecte o celular nele. Não use o Parsec ao mesmo tempo: ele muda a resolução do monitor enquanto está conectado.

---

## O que não dá para fazer (limites do Windows)

- **Tela de bloqueio e avisos do administrador (UAC):** o Windows não deixa nenhum programa comum ver ou clicar neles. Se bloquear o PC estando longe, só desbloqueia quem estiver na frente dele.
- **Janelas abertas como administrador** não recebem cliques do PControl.
- Alguns **jogos em tela cheia exclusiva** aparecem pretos na transmissão. Use o modo *janela sem borda* do jogo.
- Os botões do controle do YouTube vão para a janela que está na frente no PC (normalmente o navegador que abriu o vídeo).

---

## Segurança

- Só entra quem tem a senha. Cada aparelho fica logado por até 90 dias (*Controles → Sair deste aparelho*).
- O PControl só aceita conexões da **rede local** e do **Tailscale**. Nada fica aberto na internet.
- **Trocar a senha** (desconecta todos os aparelhos):
  ```
  .venv\Scripts\python.exe server.py --senha
  ```
- Para aceitar **só pelo Tailscale** (nunca pelo Wi-Fi), mude `"allow_lan": true` para `false` no `config.json` e reinicie o PControl.

---

## Arquivos

| Arquivo | Para que serve |
|---|---|
| `configurar.bat` | Instala, define a senha, coloca para abrir com o Windows e libera no firewall |
| `iniciar.bat` | Roda com uma janela aberta (bom para ver erros) |
| `parar.bat` | Para o PControl que está rodando escondido |
| `pcontrol.log` | Registro de quando ele roda escondido |
| `config.json` | Configurações (porta, Wi-Fi permitido, favoritos) |
| `android\build.bat` | Recompila o APK (precisa do Android Studio) |
| `tools\startup.ps1 -Remove` | Tira o PControl da inicialização do Windows |
| `tools\senha.pyw` | Janela para trocar a senha (para e religa o PControl) |
| `tests\` | Testes automáticos (`.venv\Scripts\python -m unittest discover tests`) |

## Problemas comuns

- **O app não acha o PC:** o PC está ligado e com alguém logado? O celular está no mesmo Wi-Fi? No PC, abra `http://localhost:8765/conectar`, veja o endereço e digite ele no app (⚙ → *Conectar*).
- **Fora de casa não conecta:** o Tailscale está ligado no celular e no PC, com a mesma conta? Abriu o PControl em casa pelo menos uma vez depois de instalar o Tailscale?
- **Imagem travando ou atrasada:** ⚙ → **Internet: Ruim**. No Wi-Fi de casa, prefira a rede de 5 GHz.
- **Sem som:** precisa do app 1.3 (⚙ → Som no celular: ligado). O som sai do que está tocando no PC.
- **Controle não aparece no jogo:** instale o ViGEmBus (rode o `configurar.bat` de novo).
