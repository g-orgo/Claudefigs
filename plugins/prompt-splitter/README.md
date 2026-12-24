# prompt-splitter

Plugin local para dividir um prompt com vários pedidos em sessões Claude separadas, rodando em paralelo em segundo plano. A divisão é opcional: o Claude pergunta antes de lançar qualquer sessão.

## O que faz

Quando você envia um prompt com vários pedidos, numerados ou não, ou aponta para um arquivo com uma lista numerada (correções, ordens, tarefas), um hook detecta a lista e pede ao Claude que pergunte antes de agir. A pergunta tem três opções:

- Dividir em sessões (recomendado).
- Dividir e abrir abas do Konsole.
- Manter nesta sessão.

Se você escolher dividir, a skill `split` agrupa os pedidos (cada item numerado vira um grupo, salvo quando dois itens mexem nos mesmos arquivos) e lança uma sessão em segundo plano por grupo com `claude --bg`. Se escolher manter, o trabalho segue normalmente aqui.

## Detecção

- Prompt: o hook conta itens numerados no início de linha, nos formatos `1)`, `1.`, `1 -` e `(1)`. Com dois ou mais itens, ele adiciona a dica ao contexto.
- Pedidos não numerados: sem lista numerada, o hook procura pedidos separados no próprio prompt (pt-BR e inglês). Conta como pedido cada linha, item com `-`, `*` ou `+`, frase ou trecho depois de conectores como "e também", "além disso", "outra coisa", "also" e "another thing" que comece com um verbo de pedido ("corrija", "adicionar", "fix", "add") ou com "quero que"/"I want". A dica aparece com três ou mais pedidos, ou com dois quando estão em linhas diferentes ou ligados por conector. Para evitar falsos positivos, ficam de fora blocos de código, citações com `>`, verbos de leitura ou restrição ("leia", "use", "mantenha", "make sure"), "e"/"and" simples, pedidos curtos de teste ("adicione testes") e itens que detalham uma linha-guia terminada em `:` (exceto quando a guia fala em "coisas", "tarefas", "ajustes" e afins). A dica pede ao Claude que ignore a sugestão se for um único pedido com detalhes.
- Arquivos citados no prompt: tokens `@caminho` e caminhos com `/` ou terminados em `.md`, `.txt` ou `.markdown` são resolvidos a partir do diretório atual. Arquivos regulares de até 300 KB são lidos e contados do mesmo jeito. Com dois ou mais itens, a dica cita o arquivo.
- Leitura pelo Claude: quando o Claude lê um arquivo com três ou mais itens numerados, um segundo hook (`PostToolUse`, matcher `Read`) registra uma nota, uma única vez por sessão e arquivo. A nota só pede confirmação se o arquivo for uma lista de pedidos a executar; se for material de referência, o Claude a ignora.

Prompts que começam com `/` são ignorados.

## Opt-out

Inclua `[nosplit]` em qualquer lugar do prompt para manter tudo na sessão atual.

Sessões filhas iniciadas pelo plugin usam `CLAUDE_SPLIT_CHILD=1` e não se dividem de novo.

## Visualizar a execução

- `--view konsole` no `dispatch.py` (ou a opção de abas na pergunta) abre uma aba do Konsole por sessão.
- `claude agents` abre o painel visual de sessões em segundo plano.
- `claude attach <id>` abre uma sessão específica.
- `/prompt-splitter:sessions` lista as últimas 20 sessões disparadas do diretório atual, com estado e a ordem de execução; `--all` lista de todos os diretórios.
- Cada registro agora carrega `parent` (sessão pai) e `group` (um id por rodada), e o modo split-pane entrega os resultados agregados à sessão pai quando todos os filhos de um grupo terminam.

## Painel Splits

O painel lista os splits desta sessão. `/splits` abre o painel em qualquer largura; sem ele, o painel só se acopla automaticamente a partir de 144 colunas. Um clique, ou Tab e setas seguidos de Enter, abre a transcrição de um filho. O `/prompt-splitter:sessions` mostra os splits em árvore, agrupados pela sessão pai, com os filhos na ordem de execução e, quando esperam outros, a legenda "aguardando <títulos>".

No rodapé do painel fica o **Progresso atual**: um texto com o que está sendo feito agora, parado no lugar enquanto a lista rola por cima. As linhas com `✓` são o histórico, da mais antiga para a mais nova: até 5 mensagens anteriores do chat, completadas com arquivos editados e tarefas delegadas quando o item fala pouco; com vários itens, elas se intercalam por horário, com o número do item na frente. A linha com `○` é o que está sendo feito agora. O conjunto usa no máximo metade da altura do painel, e as linhas mais antigas saem primeiro. Com um item rodando, é a última mensagem do chat dele. Com vários, o Haiku junta as últimas mensagens num parágrafo só ("enquanto faço isso, também faço aquilo"), no máximo uma vez a cada 20 s e só quando alguma delas muda; enquanto ele não responde, ou se a chamada falhar, as mensagens aparecem ligadas por "Enquanto isso, em ...". Dentro de uma sessão filha o painel usa sempre essa versão simples, sem chamar o modelo. Sem nada rodando, o texto some.

## Escritório dos splits (`claude split` ou `claude --splits`)

`claude split` e `claude --splits` abrem um escritório animado em tela cheia, com uma caixa de texto para mandar um prompt ao split selecionado ou a uma pasta. É um programa próprio (`scripts/claude_office.py`) e precisa só de um terminal com truecolor.

A primeira tela é o corredor do diretório atual. Em telas a partir de 188x46 as salas ficam nas paredes diagonais ao lado da mesa, e as salas laterais ficam abaixo delas; em telas com menos de 188 colunas elas viram uma lista, e a mesa continua presente em todas as páginas. Cada sessão tem uma porta com vidraça para ver os personagens lá dentro, a label resumida da sessão e uma luz de estado (verde rodando, amarela aguardando, vermelha com falha, cinza ociosa). Só aparecem as sessões cujo split ou sessão de origem rodou neste diretório ou abaixo dele. A mesa tem máquina de café, planta e bebedouro, e os personagens andam por rotas, desviando de mesas, paredes e balcão.

A caixa vermelha sobre a mesa, ou a tecla `w`, leva a **Todas as sessões**, com as sessões de qualquer diretório. Entrar por uma porta mostra a sala da sessão, com um personagem por item e, acima de cada um, um balão com o final da atividade, no mesmo formato do painel lateral: `Voce`, `Claude`, as etapas descritivas (`Estou lendo o arquivo api.md (x3)`) e o estado na última linha. Os balões narram em primeira pessoa, com o arquivo ou comando em mão.

Cada mesa de um split usa um dos cinco kits de móveis, conforme a posição do item: clássica, retrô, gamer, ateliê e biblioteca. O kit define o tampo, a cadeira, o monitor, o teclado e os objetos sobre a mesa (`office/props.py` e `office/deskitems.py`).

| Estado do split | O que o personagem faz |
| --- | --- |
| Rodando | digita, lê um papel ou fala ao telefone conforme a ferramenta em uso; a tela do monitor acompanha, e de vez em quando ele olha em volta ou toma um gole de café |
| Pensando | mão no queixo, balãozinho de reticências |
| Esperando outro split | levanta, vai até a mesa de quem está trabalhando e fica de caneca na mão; os dois trocam reticências e coraçõezinhos |
| Aguardando você | olha em volta na mesa, com `?` ou `!` |
| Concluído | vive o dia: toma café, cochila, lê ou fala ao telefone na mesa, passeia pela sala, visita um colega para conversar e sai pela porta para a copa, onde quem estiver lá também conversa; o balão avisa quando saiu |
| Falhou | cabeça na mesa, com um X |

Teclas: esquerda e direita mudam a seleção, sem dar a volta nas pontas; na sala, cima e baixo rolam o chat do item selecionado (com o popup de sugestões aberto, escolhem a sugestão; com a caixa em foco e sem popup, sobem e descem entre as linhas do texto, e na primeira ou última linha vão ao começo ou ao fim); Tab ou clique na caixa de texto (um painel de pixel art que flutua sobre o piso; onde não há piso livre, o piso se estende abaixo da cena) escreve nela. O texto do painel usa caracteres sextantes (U+1FB00), então o terminal precisa desenhá-los ou ter uma fonte com eles; `q` ou Ctrl+C saem (com a caixa em foco, `q` só escreve).

Na caixa de texto, Enter envia (o texto sai da caixa na hora, com o aviso "Enviando...", e volta se o envio falhar): na sala vai para a sessão pai da sala, que delega a operadores novos dentro dela (veja "Envio na sala"), no hall ou no depósito inicia uma sessão nova na pasta do escritório. Esc fecha o popup de sugestões, se houver, e senão tira o foco e mantém o rascunho; Ctrl+U apaga tudo, inclusive os anexos. Com `--demo` nada é enviado, e a caixa mostra "Demo: nada foi enviado". As salas mais recentes vêm primeiro. Quando não cabe tudo, a sala ganha páginas. Na sala, a roda do mouse rola o chat do balão sob o ponteiro e, fora dos balões, muda a página (Baixo volta ao fim do chat), e o botão de seta para a esquerda, ao lado da caixa de texto na sala e no depósito, volta ao escritório. As quebras de página caem entre salas, e só uma sala maior que a página inteira se divide, com `parte 2/4` na placa. Abaixo de 36x28 o programa pede para aumentar o terminal. Como o programa recebe o mouse, para selecionar texto na tela segure Shift ao arrastar. `w` vai a Todas as sessões e Esc ou Backspace voltam.

Anexos e sugestões: na caixa, Ctrl+V cola uma imagem da área de transferência (com `wl-paste`, e `xclip` como reserva). Colar ou arrastar para a caixa o caminho de uma imagem a anexa: entra um marcador `[Imagem #N]` no texto, e ao enviar o caminho vai como `@caminho`. Backspace apaga o marcador inteiro. Digitar `/` no começo do texto abre um popup com os comandos e skills do projeto (`.claude/commands`) e do usuário (`~/.claude/commands` e `~/.claude/skills`), e os dos plugins ativos (`settings.json`, `enabledPlugins`, instalados em `plugins/installed_plugins.json`), que aparecem como `plugin:nome`; digitar `@` abre um popup com os arquivos da pasta de destino. Cima e baixo escolhem a sugestão, Tab ou Enter a aceitam (Enter sem popup envia), Esc fecha o popup, e um clique na linha também aceita. O popup mostra até cinco linhas, acima da caixa, e some quando o texto deixa de casar com o gatilho.

Mouse: passar por cima de um balão, porta ou entrada seleciona o elemento, que ganha uma borda branca grossa; com a caixa de texto em foco a seleção não muda, para o destino do rascunho continuar o mesmo. Passar sobre a caixa só a destaca, sem dar foco. Clicar em um balão seleciona o split e abre a sessão; a roda rola o chat do balão sob o ponteiro e, longe dos balões, muda a página da sala. Enter, quando o split selecionado está fora da página mostrada, só traz a página de volta, sem abrir nada. Como o programa captura o mouse, para copiar texto da tela segure Shift ao arrastar.

Enter e clique abrem a sessão no diretório do split, sempre com a caixa de texto para continuar a conversa. Sessão que o `claude agents` conhece, viva ou encerrada, abre com `claude attach <id>`, que acorda a encerrada. Sessão que saiu do registro (depois de um `claude rm`, por exemplo) abre com `claude --resume <id completo>`, lido da transcrição. Um split que ainda não começou não tem o que abrir, e o rodapé avisa.

Os personagens seguem o estilo de hotel em pixel art: bonecos de 34 px de largura em 3/4, montados por partes (cabeça, cabelo, tronco, braços e pernas) em `office/rig.py`, `office/figure.py` e `office/poses.py`, com a mobília das salas em 2x. Cada mesa ocupa cerca de 92 colunas e 42 linhas: em 200x60 cabem 2 por página, e um terminal mais largo e alto mostra mais. No hall e no depósito os bonecos aparecem em meio tamanho, como numa vista afastada.

Opções: `--demo` mostra splits de exemplo; `--snapshot arquivo.png --size 200x60 --tick 80 --view hall|warehouse|room` grava um quadro; `--bench N` mede o tempo por quadro.

### Envio na sala

Dentro de uma sala, o que você digita vai só para a sessão pai da sala (a que criou os itens), retomada com `claude --bg --resume`. A mensagem chega com a instrução de executar o pedido com um ou mais operadores novos dentro daquela sessão, sem criar sessões novas, sem dividir pelo prompt-splitter e sem repassar aos itens. O destino aparece como "Para: sessao da sala: <título> (novo operador)". Os itens da sala nunca recebem a mensagem nem são retomados por ela. Sala sem sessão pai não envia e mantém o rascunho. Se a sessão pai estiver registrada em segundo plano e parada (bloqueada, concluída, ociosa), o escritório a para antes de retomar, para que continue com o mesmo id e nunca em uma cópia; se ela estiver rodando naquele momento, o envio é recusado ("A sessao da sala esta rodando: envie quando ela parar") e o rascunho fica na caixa. Retomar itens parados pelo limite de uso continua automático (aviso de retomada).

### Limite de sessões simultâneas

O dispatch não abre todas as sessões de uma vez. Ele calcula quantas cabem na memória e inicia só essas; o resto aparece como "na fila" e começa sozinho conforme as vagas se liberam. O limite é global, somando todos os grupos de split. No automático, ele é o menor entre metade das threads da CPU e metade da RAM dividida por 1500 MB (em um PC de 16 GB com 12 threads, dá 5). Se a RAM disponível menos uma reserva não couber mais uma sessão de 1500 MB, menos sessões são abertas. Mesmo assim, um grupo sem nenhuma sessão rodando sempre pode iniciar o próximo item, desde que haja vaga no máximo de sessões e 1024 MB disponíveis, para a fila não travar por causa de outro grupo ou de um programa pesado. Com pressão de memória no kernel (PSI some avg10 >= 10), nada novo é iniciado.

Configuração opcional em `~/.claude/prompt-splitter.json`:

- `max_sessions`: inteiro >= 1 ou `"auto"` (padrão).
- `session_mb`: memória estimada por sessão (padrão 1500).
- `reserve_mb`: reserva livre mantida (padrão, o maior entre 2048 e 15% da RAM).

Flags do `dispatch.py`:

- `--max N`: troca o máximo por um número só nessa execução.
- `--revive`: reinicia as filas cujo waiter morreu (reboot ou crash), de qualquer versão. O que ainda falta iniciar vem do registro de envios, então nada que já rodou roda de novo.

Isso também acontece sozinho: ao abrir uma sessão do Claude, ao enviar um prompt e, com o escritório aberto, uma vez por minuto. O modo automático ignora filas paradas há mais de 7 dias.

Quando o escritório retoma várias sessões depois de um limite de uso, vale o mesmo máximo: o que não couber aparece como "N na fila, esperando memoria" e é tentado de novo a cada 15 s.

### Limite de uso

Quando um split para por causa do limite de uso do Claude (o de 5 horas, o da sessão ou o semanal), o escritório abre um aviso no estilo do escritório, com quantos pararam e quando o limite volta. Depois que o limite é liberado, o visualizador continua esses splits sozinho. A retomada acontece na primeira vez que você voltar ao escritório: apertando qualquer tecla ou clicando, mudando entre o hall, as salas e o depósito, trocando o foco para o terminal ou abrindo o visualizador. Nesse momento aparece o aviso "Continue de onde parou: o limite de uso foi liberado.".

Só contam as paradas das últimas 24 horas (e as do limite semanal, dos últimos 8 dias). Cada parada é retomada uma vez, e só é tentada de novo se a retomada falhar. A sessão principal interativa, de onde você mandou o trabalho, não é retomada.

O comando vem do wrapper `scripts/claude-split.bash`, carregado pelo `~/.bashrc`, que repassa qualquer outro uso ao `claude` real:

```bash
[ -f "$HOME/.claude/local-plugins/plugins/prompt-splitter/scripts/claude-split.bash" ] && . "$HOME/.claude/local-plugins/plugins/prompt-splitter/scripts/claude-split.bash"
```

## Prompts enviados da sessão principal

Com uma filha aberta no painel, o que você digita no composer da sessão principal vai para essa filha. Na filha, ele chega como um prompt seu, e não como "mensagem de outra sessão": o mod reenvia o texto com `$.prompt.submit({ text, asUser: true })` e descarta a entrega original.

O hook `session.receive` não informa qual sessão enviou a mensagem, e o campo `from-plugin` é só o que o remetente declara. Por isso, antes de enviar, a sessão principal grava um ticket em `~/.claude/state/prompt-splitter-routes/<sessão filha>.json` com a sessão de origem, o texto e a hora. A filha (`CLAUDE_SPLIT_CHILD=1`) só trata a mensagem como sua quando:

- ela veio de outra sessão com `from-plugin="prompt-splitter"`;
- existe um ticket com o mesmo texto, criado há no máximo 2 minutos;
- a origem do ticket é a sessão `parent` registrada para essa filha em `~/.claude/state/prompt-splitter.jsonl`.

Cada ticket vale para uma única entrega. Qualquer outra mensagem entre sessões, inclusive de uma filha irmã ou de outro plugin, segue com o tratamento padrão. O limite de confiança é o usuário local: um processo seu que consegue escrever em `~/.claude/state` também consegue forjar o ticket.

## Cadeias e paralelismo

Cada grupo do plano pode ter `"after": ["<name>", ...]`, com os nomes dos grupos que ele espera terminar. Os grupos ligados por `after` formam uma **cadeia**: os itens da cadeia rodam em sequência e aparecem numerados como `K.S` (cadeia K, passo S). Grupos sem nenhum vínculo são independentes, rodam ao mesmo tempo e aparecem como `K`. O `dispatch.py` registra cada item com `index`, `label` (`K` ou `K.S`), `chain`, `step`, `chain_len`, `mode` (`async` para itens isolados, `sync` para os da cadeia) e `after`.

Um item com dependências não é lançado na hora: ele fica registrado com `state: "waiting"` e um processo de espera (`dispatch.py --wait <state.json>`, em `~/.claude/state/`) o lança quando todas as dependências terminam, consultando `claude agents` a cada 15 s. Nomes desconhecidos ou ciclos param o dispatch com código 2, sem lançar nada. Quando o pedido é sequencial ("um de cada vez", "em sequência"), a skill encadeia todos os grupos.

Na tabela do dispatch e no `status.py`, `✓` indica item completo e `○` indica item em andamento ou aguardando. Um item cuja sessão terminou o turno e aguarda o usuário aparece como "concluida, aguarda voce" (completo); se a última resposta do filho é uma pergunta sem resposta, aparece como "aguarda sua resposta". No painel Splits, só fica cinza o item que ainda não começou por depender de outro processo (cadeia síncrona aguardando); item já iniciado, rodando ou concluído, mantém a cor da sua cadeia.

Quando todos os filhos de um split terminam, as respostas finais são entregues à sessão pai uma única vez. O registro durável dessas entregas fica em `~/.claude/state/prompt-splitter-delivered.json`.

## Pedidos novos numa sessão de split

Uma sessão que já pertence a um split (a sessão principal que despachou o grupo, ou um dos itens, inclusive quando o pedido chega pelo painel Splits) não abre grupo nem sessão nova para um pedido novo: ele vira um item novo do mesmo grupo. O hook avisa na própria sessão ("this session belongs to split group <id>") e o `dispatch.py` anexa sozinho: mantém o `group` e o `parent`, continua a numeração depois dos itens existentes e grava `batch` 2, 3... em cada anexo. O `after` pode citar itens que já existiam no grupo. Cada lote é entregue à mesma sessão principal quando todos os seus itens terminam, mesmo que o primeiro lote já tenha sido entregue (a entrega fica registrada como `<grupo>.<lote>`). `--append <grupo>` escolhe o grupo explicitamente e `--new-group` força um grupo novo; o salão do escritório sempre usa `--new-group`, porque ali cada pedido abre uma sala nova.

## Retomada automática

Cada envio tem um supervisor em segundo plano (`dispatch.py --wait`). Ele acompanha os splits até cada um terminar de verdade, por até 7 dias, e retoma os que pararem no meio com `claude --bg --resume`, na mesma sessão:

- limite de uso: 1 minuto depois do reset, ou a cada 15 minutos quando o horário do reset é desconhecido, sem limite de tentativas;
- erro da API: depois de 1, 3, 10 e 30 minutos, até 4 tentativas;
- sessão cortada no meio: depois de 1 minuto, até 3 tentativas;
- contexto cheio (auto-compact thrashing): depois de 1 minuto, até 2 tentativas, com a instrução de ler em trechos pequenos.

O motivo da parada vem da conversa do próprio split. Um split parado não conta como completo e não libera os itens que dependem dele. Um split que você parou, que espera uma resposta sua, que está marcado como concluído ou cuja sessão foi trocada nunca é retomado sozinho. Esgotadas as tentativas, ele aparece como `parou sem terminar`; parada com mais de 24 horas não é retomada sozinha e aparece como `nao terminou`. O resultado entregue à sessão pai traz `NAO TERMINADO` e o motivo em cada item inacabado, e é entregue de novo se o item terminar depois.

Para marcar um split como concluído à mão: `/prompt-splitter:done <id ou nome>` (`--undo` desfaz, `--list` lista).

## O que cada split recebe

Só o pedido original e os fatos daquela tarefa que ele não consegue descobrir sozinho. O dispatch acrescenta uma linha de escopo e nada mais: nem quantos splits existem, nem o que os outros fazem, nem um resumo do projeto.

## Sessões ocultas no `/resume`

As sessões `split-*` são filhas de background e não aparecem no `/resume`: só a sessão pai fica na lista, e ao retomá-la o painel Splits abre de novo. Um hook de `Stop` e de `PostToolUse` (só quando `CLAUDE_SPLIT_CHILD=1`) grava um registro `{"type":"continued-in",...}` no fim do transcript da filha, sem espaços, porque o Claude Code procura esse texto exato. O alvo é o transcript do pai quando ele está na mesma pasta de projeto; senão, a própria filha (o filtro só exige que o alvo exista). O registro não muda o mtime do arquivo e é ignorado quando a própria filha é carregada (`claude attach` e `--resume <id>` continuam funcionando). No `/resume`, Ctrl+A (todos os projetos) também não mostra as filhas.

Como rede de segurança, um hook de `SessionStart` roda `scripts/hide_resume.py --all --quiet` em segundo plano. Ele só relê arquivos cujo tamanho ou mtime mudou desde a última checagem (`~/.claude/state/prompt-splitter-hidden.json`). Para rodar na mão:

```
python3 scripts/hide_resume.py --all
```

O comando imprime `hidden N of M` e pode ser repetido sem duplicar marcadores.

Limitação: uma filha só some depois do primeiro uso de ferramenta ou do fim do turno; nos primeiros segundos após o disparo ela ainda pode aparecer.

A sessão principal nunca é escondida, mesmo quando um split passa a hospedá-la. Se uma sessão sumiu do `/resume` por engano, restaure pelo id completo (há uma cópia de segurança em `~/.claude/state/prompt-splitter-backup/`):

```
python3 scripts/hide_resume.py --unhide <id completo> [--dry-run]
```

## Visor `--splits` e o `/resume`

Na caixa de texto do escritório, `/resume` e `/continue` (alias) são recusados com o aviso "/resume fica desabilitado no visor de splits", e o rascunho fica na caixa. Os dois também saem das sugestões de `/`.

## Cuidados

Sessões paralelas que editam os mesmos arquivos ou o mesmo repositório git podem conflitar. A skill avisa no plano quando isso parece provável, mas a decisão de agrupar fica com você.

Na primeira vez em um diretório, rode `claude` nele e aceite a confiança do workspace; sem isso o `dispatch.py` para com uma mensagem clara.
