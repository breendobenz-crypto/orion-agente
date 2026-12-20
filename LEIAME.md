# Agente ORION — vídeo na pasta do Drive vira post agendado

**O que faz (sozinho, a cada 30 minutos):**
1. Vê se tem vídeo novo na pasta "Vídeos ORION" do Drive.
2. Escolhe a música (entre as da pasta "Músicas ORION") e mixa por baixo da voz.
3. A IA escreve a legenda do Instagram, o texto do TikTok e título/descrição do YouTube. O "cérebro" é, em ordem: **Gemini** (chave grátis) > **Claude** (pago) > **regras prontas** (sem IA, custo zero). Se um falha, ele usa o próximo.
4. Envia o vídeo ao Buffer e agenda nos 3 canais, no próximo horário livre da tabela (`horarios.json`).

Se a fila do Buffer estiver cheia (limite de 10 posts do plano grátis), o vídeo espera e entra quando abrir espaço.

## Configuração (uma vez só — mais fácil no notebook)

### 1. GitHub
1. Crie uma conta em github.com (grátis) e um repositório **privado** chamado `orion-agente`.
2. Em "Add file > Upload files", arraste **todo o conteúdo** desta pasta, incluindo a pasta oculta `.github`.
   (Se a pasta `.github` não subir, use "Add file > Create new file", digite `.github/workflows/orion.yml` no nome e cole o conteúdo do arquivo.)

### 2. Pasta de músicas no Drive
1. No Drive, crie a pasta **Músicas ORION** e coloque dentro todas as faixas do arquivo `Musicas_limpas.zip` (descompactado), com os **mesmos nomes de arquivo**.
2. Compartilhar > "Qualquer pessoa com o link" > Leitor.
3. Copie o código da pasta: é o trecho final do link, depois de `/folders/`.

### 3. Chaves (ficam só nos "Secrets" do GitHub, nunca no chat)
No repositório: **Settings > Secrets and variables > Actions > New repository secret**. Crie estes:

| Nome | De onde vem |
|---|---|
| `GOOGLE_API_KEY` | console.cloud.google.com > novo projeto > "APIs e serviços" > ativar **Google Drive API** > Credenciais > Criar chave de API |
| `GEMINI_API_KEY` *(opcional, grátis)* | aistudio.google.com/apikey > Criar chave de API |
| `ANTHROPIC_API_KEY` *(opcional, pago)* | console.anthropic.com > API Keys (precisa de créditos) |
| `BUFFER_API_KEY` | Buffer > Settings > API. Marque as permissões de posts **e de assets/upload** (leitura e escrita) |
| `DRIVE_MUSIC_FOLDER_ID` | código da pasta Músicas ORION (passo 2) |

(Opcional) `DRIVE_VIDEOS_FOLDER_ID` — só se trocar a pasta de vídeos. Por padrão usa a pasta "Vídeos ORION" atual.

### 4. Testar sem agendar nada
Aba **Actions > Agente ORION > Run workflow**, coloque `1` em "dry_run" e rode. Ele mixa o vídeo e mostra o plano (música e legendas) no log, sem enviar nada ao Buffer. Se der certo, rode de novo com `0`.

Depois disso é só jogar o vídeo na pasta do Drive.

## Custo
GitHub Actions, Drive, Buffer (plano grátis) e Gemini (plano grátis) não cobram nada nesse uso. Sem nenhuma chave de IA, o agente funciona do mesmo jeito com as regras prontas (música escolhida pelo catálogo e legendas de modelo).

## Ajustes
- **Forçar um cérebro:** `PLANEJADOR` = `gemini`, `claude` ou `regras`.
- **Horários:** edite `horarios.json` (hora cheia por dia da semana, 0 = segunda).
- **Volume da música:** secret/variável `VOLUME_MUSICA` (padrão 0.75; maior = mais alta).
- **Marca "conteúdo gerado por IA":** vem ligada. Para desligar, `CONTEUDO_IA` = `0`.
- **Limite da fila:** `MAX_AGENDADOS` (padrão 10, o limite do plano grátis do Buffer).

## Avisos
- Quem tiver o link das pastas consegue ver o que está nelas. Não deixe nada privado ali.
- Músicas tiradas do Instagram podem ter direitos autorais: TikTok e YouTube podem silenciar ou limitar o vídeo.
- Se um vídeo falhar 3 vezes, o agente para de tentar nele (veja o motivo no log da aba Actions).
- O código não foi testado contra as contas reais (Drive, Claude e Buffer), só as partes de mixagem, horários e montagem dos pedidos. Use o teste "dry_run" primeiro.
