# Bom senso band

Mod do Claude Code que acompanha o plugin `bom-senso`, com duas bandas acima do prompt, no proprio terminal:

- **Exemplo novo:** quando o modelo registra um exemplo com `store.py add --timer 20 --session <id>`, a banda mostra a regra, a contagem de 20 s e os botoes "Nao registrar" e "Nao perguntar mais". Sem resposta, o exemplo fica aceito. A banda le `~/.claude/state/bom-senso/pending.json` a cada segundo e chama `store.py decline <sessao>` ao recusar.
- **Perguntas do Claude:** quando o `AskUserQuestion` tem, em toda pergunta, uma opcao cujo rotulo traz "(Recommended)" (ou "(Recomendado)"), a banda mostra "seguindo o recomendado em 5s" e o botao "Ver alternativas". Sem objecao em 5 s, a resposta recomendada volta ao modelo como se tivesse sido escolhida, com um aviso para ele contar isso em uma linha. Clicar no botao (ou ctrl+x tab e Enter) ou digitar "alternativas" (ou "opcoes") e Enter cancela: o prompt digitado e descartado e o dialogo normal abre. Pergunta sem opcao recomendada, ou com mais de uma numa pergunta de escolha unica, abre o dialogo direto.

Testes: `claude plugin test .` na pasta do mod.
