# Medição local de uso e eficiência

## Três medidas diferentes

- **Franquia real:** ChatGPT > Configurações > Uso, painel de uso do Codex ou `/status` no CLI. Use os limites, resets e créditos efetivamente exibidos. Não estime a franquia usando preços da API, bytes ou contadores locais.
- **Contadores locais Codex:** a ferramenta experimental `python3 -m omm.usage_local` lê somente eventos conhecidos de contagem cumulativa nos arquivos JSONL do próprio usuário, sem rede, modelo, dependências Python extras, autenticação ou envio dos logs. Respeita CODEX_HOME ou ~/.codex. Não lê auth.json/config.toml nem altera sessões.
- **OMM:** usage_report mede chamadas, caracteres JSON e tempos do MCP (retenção configurada); storage_report mede dados canônicos, não toda a instalação/backup. As métricas são complementares, não somáveis a tokens.

## Instalação e uso

Execute a partir do checkout atualizado da ai-omm (Python 3.11+). Não instalar serviço residente. Não utilizar uma branch em produção sem revisão e integração autorizadas.

No começo e fim de uma tarefa ou lote comparável, use o mesmo escopo e raiz do projeto. Omita --project-root somente se quiser observar todos os logs locais. Escolha uma raiz absoluta ou relativa existente; a atribuição usa o cwd registrado no session_meta, não uma garantia de que toda atividade da sessão ocorreu no projeto. Se o projeto usa worktrees fora da raiz, faça uma seleção coerente, sem sobrepor seleções ao agregar. Os recibos privados não sobrescrevem arquivos.

```bash
mkdir -p ~/.local/state/omm/usage
python3 -m omm.usage_local snapshot --scope xash-cso \
  --project-root /caminho/do/xash-cso \
  --save ~/.local/state/omm/usage/xash-antes.json

# Executar o trabalho autorizado, sem gastar cota só para medir.

python3 -m omm.usage_local snapshot --scope xash-cso \
  --project-root /caminho/do/xash-cso \
  --save ~/.local/state/omm/usage/xash-depois.json
python3 -m omm.usage_local delta \
  ~/.local/state/omm/usage/xash-antes.json \
  ~/.local/state/omm/usage/xash-depois.json --accepted 1
```

Use nomes únicos por lote. --accepted é quantidade de entregáveis realmente aceitos com gates completos, não de comandos/tentativas. Omita quando não houver aceite. Opcionalmente, em ambos snapshots, inclua --quota-window weekly --quota-used 25 --quota-reset <ISO-8601-com-fuso> (exemplo: 25 significa 25% usado, não restante). Use o valor e reset reais do mesmo medidor e conta, anotados no momento da captura; o delta em pontos percentuais é exibido somente para janelas iguais, ainda não encerradas e sem queda do percentual. A ferramenta não acessa nem identifica sua conta. Esse delta é de conta, não custo do projeto, e inclui outros usos compartilhados. Não faça estimativa quando o medidor não estiver disponível.

## Interpretação

- Contadores cumulativos não são eventos somáveis: uma atualização de cota pode repetir o último contador. Deduplicação por identidade de sessão (hash no recibo) e último snapshot não regressivo, incluindo cópias arquivadas. Soma observada = entrada + saída; entrada em cache e raciocínio são subconjuntos, não adicionar novamente. O campo total_tokens pode ter normalização de contexto; não é usado como custo.
- Delta: compara somente sessões com baseline em ambos os recibos. Novas sessões aparecem separadamente com seus contadores cumulativos observados: não sabemos se herdam contexto/contadores, nem quando todo o consumo ocorreu. Sessões desaparecidas, conflitantes, sem contadores, formato desconhecido ou leitura parcial são explicitadas; não zerar nem estimar silenciosamente. Não somar contadores de forks como se fossem cobrança. Nenhuma garantia de cobertura de subagentes, outros dispositivos, sessões cloud, Work/ChatGPT, logs ausentes ou formatos futuros. O modo inicial suporta session_meta e event_msg/token_count com os quatro contadores inteiros; não mistura token_usage_record ou eventos genéricos sem validar semântica. Não usar relatório sem cobertura suficiente como total da conta.
- Recibos locais incluem hashes de identidade/seleção e timestamps, contadores e cobertura. Não exporte recibos integrais por padrão. A saída resumida pode ser integrada ao checkpoint OMM existente, junto com critérios aceitos, modelos/esforço observáveis, revisão, tipo de tarefa, número de reexecuções motivadas, métricas OMM do mesmo intervalo quando disponíveis e diferenças de ambiente. Não criar memória por evento. Sem prompts, credenciais, transcrições ou dados de cobrança.
- Compare lotes equivalentes antes/depois, mesma qualidade/gates, modelo/esforço e ambiente quando possível; mantenha separados cache frio/quente, manutenção e desenvolvimento. Registre lacunas de cobertura e quantidade de novas sessões. Se baseline histórico não existe, comece agora; não declare redução percentual da franquia. Evite escanear logs em loop; medir em checkpoints significativos. A ferramenta lê logs localmente, mas não injeta conteúdo bruto no contexto.

## Ver só o necessário na OMM

`usage_report` continua devolvendo o relatório anterior quando nenhum modo é
informado. Os modos novos são opcionais. Eles comparam números por código,
sem pedir análise a um modelo.

Na ferramenta `usage_report` do seu cliente MCP, use:

```json
{"mode":"compact","scope":"meu-projeto","days":7}
```

Você recebe totais, período UTC e cobertura da medição. Para ver também as
ferramentas que mais transportaram texto e os erros, peça esses grupos:

```json
{"mode":"compact","scope":"meu-projeto","days":7,"groups":["tools","errors"],"top":5}
```

`groups` pode conter `tools`, `projects`, `daily`, `errors`, `latency`,
`source_errors` e `origins`. Só os grupos pedidos saem na resposta. `top` vai
de 1 a 100; os totais sempre incluem os grupos omitidos. `truncated` avisa
quais listas foram cortadas. O corpo JSON compacto fica limitado a 16 KiB
em UTF-8, antes do envelope do protocolo. O corte conserva totais e cobertura.
Sem banco de medição ou com coleta desativada, os totais ficam indisponíveis, em vez de
aparecer um zero inventado.

## Comparar duas observações sem repetir análise

Pense na captura como uma foto do contador. A comparação mostra quanto o
contador avançou desde aquela foto. Não precisa reenviar dois relatórios
grandes para um modelo fazer a subtração.

1. Ao começar o intervalo, chame `usage_report` com
   `{"mode":"snapshot","scope":"meu-projeto","days":1}`.
2. Guarde o `snapshot_id` retornado. A captura completa fica localmente na OMM;
   você recebe apenas seu identificador e um resumo.
3. No próximo ponto de controle, chame
   `{"mode":"delta","baseline_id":"IDENTIFICADOR_RECEBIDO","groups":["tools","errors"],"top":5}`.
4. Confira `compatible` e a cobertura. Depois de tratar o resultado, guarde
   `next_baseline_id` como a próxima base e `change_id` como a mudança já vista.
   No pedido seguinte, envie esse último valor em `seen_change_id`.

Os identificadores acima são marcadores de exemplo. Copie os valores reais
recebidos; não invente um hash.

Se a mesma evidência for reenviada com seu `seen_change_id`, `already_seen`
fica verdadeiro e `should_analyze` fica falso. Ao avançar a base, a próxima
comparação conta somente o trabalho novo. Duas ocorrências novas com números
iguais continuam sendo mudanças diferentes, porque os contadores acumulados
são diferentes. Manter apenas uma base antiga e somar resultados sobrepostos
conta o mesmo trabalho mais de uma vez: o consumidor precisa avançar a base.
Não há uma caixa de alertas ou confirmação escondida no servidor.

`no_material_change=true` significa que nenhum limite configurado foi atingido.
Pode ter havido trabalho pequeno; veja `has_activity` e os totais. Por padrão,
uma falha nova merece atenção; volume de chamadas e de texto não tem limite
presumido. Para definir seus próprios limites, use, por exemplo:

```json
{"mode":"delta","baseline_id":"IDENTIFICADOR_RECEBIDO","material_thresholds":{"failures":1,"calls":100,"chars":100000}}
```

Os limites são números positivos; `null` desliga um deles. Isso não representa
preço nem franquia. `should_analyze` é uma sugestão no resultado: o código não
chama modelo, não envia aviso e não cria agendamento. O consumidor pode
tratar ausência de mudança por código e pedir análise só para uma mudança
material nova. `usage_report` não mede a própria consulta. Duas coletas sem
trabalho entre elas não fabricam atividade.

### Quando a comparação não é válida

| Situação | Resultado |
| --- | --- |
| Processo reiniciado, banco de uso preservado | Os contadores continuam comparáveis. `observer_process_changed` avisa a troca do processo observador; também pode ocorrer entre trabalhadores do servidor. |
| Banco recriado ou apagado | `dataset_reset`; não calcula um delta entre bancos distintos. |
| Base ausente, descartada ou corrompida | `baseline_missing`; oferece nova base local. Uma linha de captura inválida pode ser refeita, sem alterar os contadores. |
| Retenção mudou ou dias antigos saíram da janela | `retention_changed` ou `retention_expired`. |
| Grupo sumiu ou contador diminuiu | `missing_counter_groups` ou `counter_regression`; não interpreta a perda como economia. |
| Detalhes da captura excederam os limites | `incomplete_snapshot`; não compara apenas os maiores grupos. |

Nos casos de incompatibilidade, `compatible=false`, `totals=null` e um motivo explícito substituem
o delta. Não há percentual de economia. Confira o motivo e aceite a nova base
para recomeçar a observação. A coleta desativada informa `collection_disabled`.

Os dias são UTC, inclusive na virada da meia-noite. Sem `end_day`, a janela da
base acompanha o dia atual e mantém o início original enquanto houver retenção.
Com `start_day` e `end_day` explícitos, os dois limites ficam fixos. O modo delta
reaproveita filtros e janela da base; mudar a seleção impede a comparação.
Uma captura sem novos contadores pode conservar seu `captured_at` original.
`observed_at` mostra a coleta atual; no delta, `interval.end` mostra essa nova
observação e `state_first_observed_at` mostra a primeira foto desse estado.

O servidor guarda até 16 capturas no total, compartilhadas entre consumidores,
por até o período de retenção. Cada captura tem limite de 2 MiB e 10.000 linhas
por coleção de contadores. O descarte ocorre nas próximas coletas, sem serviço
extra. Os detalhes da resposta podem ser cortados sem invalidar os totais de
uma captura completa. Falhas de gravação da medição são informadas; chamadas
que não foram registradas não podem ser reconstruídas. A primeira data observada
não prova cobertura de dias anteriores à instalação.

O delta oferece ferramentas, projetos, dias, categorias de erro e declarações
de origem. Faixas de latência e amostras de falha por caminho continuam no
modo compacto; se pedidas no delta, a cobertura informa que esse detalhe não
está disponível. Não se subtraem percentis ou listas parciais.

## Origem declarada: informação opcional, sem adivinhação

Uma chamada sem informação de origem continua como `unknown`, mesmo quando
seu nome parece indicar agente, automação ou projeto. Clientes antigos seguem
funcionando. Origem não é autenticação, identidade comprovada ou cobrança.

Um cliente HTTP autenticado pode enviar as declarações abaixo. A aplicação
lê a declaração do pedido atual: um segundo pedido sem os campos volta a ser
desconhecido. Campos inválidos são ignorados sem impedir a operação.

| Cabeçalho | Valores permitidos |
| --- | --- |
| `X-OMM-Usage-Origin` | `agent`, `automation`, `local_client`, `interactive_client`, `unknown` |
| `X-OMM-Usage-Purpose` | `development`, `administration`, `research`, `validation`, `transport`, `unknown` |
| `X-OMM-Usage-Delivery` | `model`, `mechanical`, `unknown` |
| `X-OMM-Usage-Task` | UUID v4 aleatório, novo por tarefa; opcional. |

Não coloque nomes de pessoas, e-mails, sessão do provedor, prompts, caminhos,
URLs ou segredos nesses campos. Não há texto livre. A tarefa é guardada somente
como uma impressão digital com chave local, não como o UUID recebido. Até 512
combinações novas por dia são registradas; chamadas além desse limite continuam
nos totais e na cobertura desconhecida. O servidor confia apenas que o cliente
**declarou** uma categoria: `confidence=client_declared` não confirma sua verdade.
Cada campo ausente permanece desconhecido, mesmo quando outro foi informado.

`mechanical` diz que um programa recebeu o conteúdo; `model`, que o cliente
declara enviá-lo a um modelo. Nenhum dos dois prova quanto foi cobrado.
`omm.local_tools` declara seu transporte de arquivos como mecânico. Integrações
Python locais podem usar `omm.usage_context.declared_usage(...)`; a conexão por
entrada/saída local, chamada stdio, permanece desconhecida sem essa declaração
explícita. HTTP sem o middleware de autenticação também permanece desconhecido.

## Recibo agregado por entrega

Depois das duas capturas locais de `omm.usage_local`, gere um recibo menor:

```bash
python3 -m omm.usage_local delivery antes.json depois.json \
  --accepted 1 --save entrega.json
```

Rode no computador que guarda as capturas. Troque os nomes pelos arquivos reais
do mesmo lote. Use `--accepted` apenas para entregas já aceitas. O arquivo novo
tem acesso privado e não sobrescreve um existente. A saída não leva sessões,
identificadores de tarefas, caminhos, projetos, mensagens ou logs brutos.

Se também salvou a resposta JSON de `usage_report(mode="delta")`, acrescente
`--transport transporte.json`. O recibo mantém três blocos separados:
transporte observado na OMM, contadores locais comparáveis e a variação do
medidor oficial que você informou manualmente. Cada observação mantém seu
próprio intervalo. Sessões novas e perdas de cobertura continuam separadas.
Transporte incompatível fica indisponível, sem virar zero. Nenhum desses blocos
atribui a franquia da conta à entrega nem estima custo.

O comando lê capturas agregadas locais. Não consulta o modelo, não envia os
logs e não grava o recibo na OMM automaticamente. O `receipt_id` reconhece o
mesmo recibo sem carregar as identidades privadas das sessões.

## Medida reproduzível desta mudança

Na raiz do repositório, rode `python3 -m tests.measure_usage_views`. O teste
usa uma pasta temporária e dados inventados: 120 chamadas, 120 grupos e quatro
projetos. Não lê sua instalação nem chama rede ou modelo. Estes são bytes reais
do corpo JSON compacto em UTF-8, antes do envelope MCP e de `runtime_phases`:

| Resposta | Bytes | Chamadas à função de relatório |
| --- | ---: | ---: |
| Relatório anterior, padrão | 16.784 | 1 |
| Compacto, só totais e cobertura | 569 | 1 |
| Compacto, cinco ferramentas e cinco grupos de erros | 1.625 | 1 |
| Base inicial para comparação | 598 | 1, no início |
| Delta sem atividade nova | 1.163 | 1 |
| Delta com uma falha nova, ferramentas e erros | 1.392 | 1 |

Nesse exemplo, o compacto com totais reduz o corpo em **96,61%**. A redução
de chamadas por consulta é **zero**: os dois modos fazem uma consulta. A base
para delta exige uma consulta inicial adicional. Tamanhos podem variar com
dados, datas e versão; o script imprime os valores atuais. Totais iguais,
ausência de análise na repetição e atenção à falha nova são conferidos no
resultado. A comparação foi executada sem modelo; não mede nem promete
economia de créditos ou de assinatura.

## Compilação no Linux

Ccache e jq são opcionais. Exemplo Debian/Mint: sudo apt install ccache jq. Configure ccache --max-size=5G somente se houver espaço. Para CMake, configure CMAKE_C_COMPILER_LAUNCHER e CMAKE_CXX_COMPILER_LAUNCHER como ccache na árvore de build apropriada; para Waf/outros sistemas e toolchains de consoles, conferir suporte e receitas vigentes, sem trocar compilador/flags indiscriminadamente. Medir ccache --show-stats antes/depois, tempo, hits/misses e binário/gate exigido. Cache é descartável e não prova aceite. Não arquivar o cache na OMM. Nenhuma instalação é feita por este módulo.

## Referências

- https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan
- https://github.com/openai/symphony/blob/main/elixir/docs/token_accounting.md
- https://github.com/openai/codex/issues/14489
- https://ccache.dev/manual/latest.html

Validação por fixtures sintéticas e CI; a compatibilidade com os logs realmente presentes no computador precisa ser conferida após disponibilização. Não há leitura automática de medidor de cobrança, coletor residente ou acesso remoto a sessões locais. Extensões para formatos/provedores e captura de limites só após verificar contrato e autorização.
