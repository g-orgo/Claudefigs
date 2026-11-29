# Bom senso

Refina as etapas da pipeline dos agentes com verificacoes de bom senso e mantem um registro das situacoes em que elas faltaram, para evitar retrabalho com coisas obvias.

## Como funciona

- **Sessao principal (`SessionStart`):** injeta o checklist por etapa (`data/brain.md`) e as regras que voce registrou. Tambem roda depois de uma compactacao. Quando alguma verificacao afeta uma decisao ou o resultado, a mensagem final ao usuario termina com uma secao `Bom senso:` dizendo o que foi feito ou alterado por causa dela.
- **Operadores e validator (`SubagentStart`):** injeta `data/operator.md`, sem mudar os contratos. O relatorio passa a terminar com uma linha `Bom senso:`, com sobreposicoes, variantes e efeitos colaterais encontrados.
- **A cada prompt (`UserPromptSubmit`):**
  - Se o prompt cita "bom senso", a situacao e registrada direto, sem pergunta.
  - Se so parece correcao, o modelo registra o exemplo sem perguntar e mostra, no proprio terminal, uma banda acima do prompt com contagem de 20 s e os botoes "Nao registrar" e "Nao perguntar mais" (mod `bom-senso-band`). Sem resposta, o exemplo fica aceito; a sessao nao espera o timer. Fora da janela, use `/bom-senso:exemplos --remove <id>`. Se for um pedido novo, ele ignora em silencio.
  - Se o assunto bate com um exemplo do registro (3 palavras-chave ou mais), a regra entra no contexto.
- **Perguntas do Claude (`AskUserQuestion`):** quando toda pergunta tem uma opcao marcada "(Recommended)", o mod `bom-senso-band` mostra acima do prompt "seguindo o recomendado em 5s" com o botao "Ver alternativas". Sem objecao, a opcao recomendada e escolhida sozinha e o modelo avisa em uma linha. Para ver as opcoes, clique no botao (ou ctrl+x tab) ou digite "alternativas" e Enter: o prompt e descartado e o dialogo normal abre. Pergunta sem opcao recomendada abre o dialogo direto.

Sessoes de split nao recebem a sugestao, porque nao ha ninguem para responder, e mensagens de plugins sao ignoradas.

## Comandos

- `/bom-senso:estado`: mostra o estado e a contagem de exemplos. O Bom senso fica sempre ativo, sem opcao de desligar.
- `/bom-senso:exemplos [--category <nome>]`: lista o registro.
- `/bom-senso:exemplos --remove <id>`: remove um exemplo seu.
- `/bom-senso:registrar <situacao>`: registra um exemplo manualmente.

## Onde ficam os dados

- **De fabrica:** `data/seed_examples.json`, publico, sem dados privados.
- **Seus:** `~/.claude/state/bom-senso/examples.jsonl`, privado, fora do repositorio publico.

Todo exemplo vale para todos os projetos: o registro nao distingue projeto.

A origem dos exemplos de fabrica esta em `docs/analise-inicial.md`.

## Testes

`python3 -m unittest tests.test_bom_senso`, na raiz do plugin.
