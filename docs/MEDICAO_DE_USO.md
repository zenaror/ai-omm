# Medição local de uso e eficiência

## Três medidas diferentes

- **Franquia real:** ChatGPT > Configurações > Uso, painel de uso do Codex ou `/status` no CLI. Use os limites, resets e créditos efetivamente exibidos. Não estime a franquia usando preços da API, bytes ou contadores locais.
- **Contadores locais Codex:** a ferramenta experimental `python3 -m omm.usage_local` lê somente eventos conhecidos de contagem cumulativa nos arquivos JSONL do próprio usuário, sem rede, modelo, dependências Python extras, autenticação ou envio dos logs. Respeita CODEX_HOME ou ~/.codex. Não lê auth.json/config.toml nem altera sessões.
- **OMM:** usage_report mede chamadas, caracteres JSON e tempos do MCP (retenção configurada); storage_report mede dados canônicos, não toda a instalação/backup. As métricas são complementares, não somáveis a tokens.

## Instalação e uso

Execute a partir do checkout atualizado da ai-omm (Python 3.10+). Não instalar serviço residente. Não utilizar uma branch em produção sem revisão e integração autorizadas.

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

## Compilação no Linux

Ccache e jq são opcionais. Exemplo Debian/Mint: sudo apt install ccache jq. Configure ccache --max-size=5G somente se houver espaço. Para CMake, configure CMAKE_C_COMPILER_LAUNCHER e CMAKE_CXX_COMPILER_LAUNCHER como ccache na árvore de build apropriada; para Waf/outros sistemas e toolchains de consoles, conferir suporte e receitas vigentes, sem trocar compilador/flags indiscriminadamente. Medir ccache --show-stats antes/depois, tempo, hits/misses e binário/gate exigido. Cache é descartável e não prova aceite. Não arquivar o cache na OMM. Nenhuma instalação é feita por este módulo.

## Referências

- https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan
- https://github.com/openai/symphony/blob/main/elixir/docs/token_accounting.md
- https://github.com/openai/codex/issues/14489
- https://ccache.dev/manual/latest.html

Validação por fixtures sintéticas e CI; a compatibilidade com os logs realmente presentes no computador precisa ser conferida após disponibilização. Não há leitura automática de medidor de cobrança, coletor residente ou acesso remoto a sessões locais. Extensões para formatos/provedores e captura de limites só após verificar contrato e autorização.
