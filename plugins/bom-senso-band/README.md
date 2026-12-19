# Bom senso band

Mod do Claude Code que acompanha o plugin `bom-senso`, com dois comportamentos no proprio terminal:

- **Exemplo novo:** quando o modelo registra um exemplo com `store.py add --timer 20 --session <id>`, a banda mostra a regra, a contagem de 20 s e os botoes "Nao registrar" e "Nao perguntar mais". Sem resposta, o exemplo fica aceito. A banda le `~/.claude/state/bom-senso/pending.json` a cada segundo e chama `store.py decline <sessao>` ao recusar.
- **Perguntas do Claude:** o dialogo do `AskUserQuestion` abre sempre na hora. Quando toda pergunta tem uma opcao cujo rotulo traz "(Recommended)" (ou "(Recomendado)"), uma linha junto do dialogo conta 10 s. Sem interacao, o dialogo fecha e a resposta recomendada volta ao modelo, com um aviso para ele contar isso em uma linha. Qualquer tecla cancela a contagem e a pergunta espera a resposta. Pergunta sem opcao recomendada, ou com mais de uma numa pergunta de escolha unica, espera sem contagem.

A interacao e detectada pelo horario de acesso do terminal (`stat` em `/dev/pts/N`), porque mods nao recebem teclas com o dialogo aberto. Sem terminal (app desktop, por exemplo), a contagem corre sem esse sensor.

Testes: `claude plugin test .` na pasta do mod.
