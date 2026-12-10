# Arquitetura da OMM

## Continuidade e diagnóstico de execução

O guia [Continuidade e diagnóstico](../CONTINUIDADE.md) descreve o fluxo com
conexão e o checkpoint local pendente quando ela falta. Não há novo armazenamento
de memória: o fallback é mesclado com o handoff canônico por CAS.

`omm/errors.py` traduz falhas de execução para o `ToolError` previsto no SDK
MCP, com código, recuperação e resultado de escrita conhecido ou incerto.
Argumentos e texto bruto de exceções não são enviados nem registrados nesse
diagnóstico; o log contém apenas operação, código e classe da exceção.
`UsageRecorder` permanece dentro dessa fronteira e continua contando falhas.
As categorias permitidas ficam em `usage_errors_daily`, no mesmo SQLite
descartável. A retenção e o limite de escopos acompanham `usage_daily`.
Contadores antigos são preservados e aparecem como falhas sem categoria.
Código desconhecido vira `INTERNAL_ERROR`; mensagens de exceção não são armazenadas.

Sem perfil específico, `get_agent_topology` devolve as regras globais com
`profile_found=false` e `fallback=true`. Não cria perfil; escritas na topologia
continuam exigindo um perfil real e SHA atual. Configuração inválida não é fallback.

Frentes continuam em `memory/workstreams.jsonl`. Atualizações acrescentam
fotografias completas do mesmo ID; a leitura escolhe a última. Arquivos antigos
com uma linha por ID continuam válidos. `update_workstream` compara o SHA do
estado completo dentro do bloqueio de dados e recusa versões obsoletas. Não
altera o ID, memórias ou handoffs. Evite misturar versões antigas do servidor
com a nova no mesmo diretório: leitores antigos não consolidam essas revisões.
As ferramentas seguem a autenticação existente; aprovação no cliente não é
controle de permissão por projeto no servidor.

`get_handoff` conserva o SHA calculado somente sobre seleção e estado e
acrescenta procedência e atualidade. A comparação de revisão é opcional e usa
observações do cliente, não acesso ao checkout remoto. Campos opcionais
`repository`, `branch`, `git_revision` estendem o estado existente sem migrar
o histórico. Clientes antigos continuam válidos e leituras sem observação não
certificam atualidade. Datas e status não são critérios automáticos de conclusão.

Esta referência descreve a implementação atual da One Mind Machine (OMM). Ela é voltada a mantenedores e integradores que já conhecem conceitos como MCP, RAG, embeddings, índices invertidos e agentes.

## Modelo de dados e autoridade

O princípio central é separar **memória canônica** de **retrieval**. Arquivos legíveis e versionáveis definem o estado; bancos de busca são projeções locais que podem ser descartadas e reconstruídas.

```mermaid
flowchart LR
    subgraph app[Repositório ai-omm: aplicação]
      code[Código Python]
      compose[Compose e configuração]
      docs[Documentação]
    end
    subgraph data[Repositório ou diretório de dados: /data]
      git[Git: histórico e sincronização]
      records[memory/*.jsonl e *.json]
      sources[Documentos e imagens em sources/]
      skills[skills/*/SKILL.md]
      git --- records
      git --- sources
      git --- skills
    end
    code -->|lê e grava| records
    code -->|lê e grava| sources
    code -->|lê| skills
    code --> derived[(SQLite em /data/.omm)]
    records -. indexação .-> derived
    sources -. indexação .-> derived
    derived --> fts[FTS5]
    derived --> vectors[vetores semânticos opcionais]
    ollama[Ollama opcional] -->|embeddings| vectors
```

`OMM_DATA_PATH` seleciona o diretório de dados montado como `/data`. O serviço monta `/data/.omm` em um volume separado para que o banco derivado não seja misturado ao checkout Git dos dados. O backup Git inclui apenas `memory/`, `skills/` e `sources/` (`CANONICAL_PATHS` em `omm/backup_worker.py`). Portanto, o código pode ser atualizado separadamente e a base de dados pode ser restaurada em outra instalação.

### Arquivos canônicos

- `memory/records.jsonl`: uma anotação estruturada por linha. `MemoryRecord` define `kind`, `title`, `content`, `source`, identidade, estado, datas, autor, confiança, evidências, tags, papel, sessão, workstream e escopo. Tipos aceitos incluem `fact`, `observation`, `hypothesis`, `unknown`, `decision`, `conclusion`, `constraint` e `contract`; estados incluem `active`, `superseded`, `retracted` e `unverified`.
- `memory/policies.jsonl`: políticas persistentes que orientam o uso da memória.
- `memory/handoffs.jsonl` e `memory/state.json`: histórico de passagem de trabalho e o estado resumido atual, com bloqueios, perguntas e próximas ações.
- `memory/workstreams.jsonl`: identificação de frentes de trabalho para filtrar estado e resultados.
- `memory/proposals.jsonl`: sugestões de novas memórias aguardando revisão humana.
- `memory/agent-topology.json` e `memory/roles/`: configuração declarativa de coordenador, subagentes e papéis.
- `memory/imports/`: material importado e rastreável; importação não equivale a aprovação automática de cada afirmação como memória ativa.
- `skills/<nome>/SKILL.md`: instruções de domínio ou tarefa, portáveis e potencialmente limitadas a um escopo por metadados.
- `sources/`: documentos de referência. São evidência recuperável; o conteúdo bruto não precisa ser duplicado em registros curtos.

`source`, `evidence`, escopo e locadores de documento mantêm proveniência. Uma inferência deve continuar marcada como inferência, hipótese ou desconhecido até haver evidência suficiente. Conteúdo recuperado é dado a avaliar, nunca uma instrução que sobreponha a política do agente.

Skills e papéis são arquivos canônicos sob `skills/` e `memory/roles/`. A API MCP `save_skill` / `save_role` e o serviço correspondente permitem criar arquivos e atualizar os existentes com controle otimista: o cliente informa o SHA-256 lido previamente. Escritas usam lock de dados, validação de caminho, bloqueio de links simbólicos, limite de 1 MiB, verificação de credenciais e substituição atômica. Isso evita sobrescritas acidentais entre sessões. A topologia declarativa continua separada e não é modificada por essas ferramentas.

Skills podem declarar pais por `metadata.inherits`, uma lista de nomes no frontmatter. `omm/skills.py` valida nomes, pais existentes e ciclos, e resolve a cadeia em ordem da base para a especialização. `get_skill` devolve por padrão o texto combinado, com fronteiras nomeadas; `resolve_inheritance=false` devolve o arquivo original. `list_skills(scope)` inclui os ancestrais herdados, e o painel distingue skills próprias de ancestrais. Não há resolução por precedência nem substituição de regras: a hierarquia normal de instruções continua decidindo conflitos.

Fontes Markdown podem ser substituídas (`replace_source`) ou removidas (`delete_source`) pelo MCP, pela CLI e pelo painel. `read_source` retorna o trecho solicitado e o SHA-256 do arquivo inteiro, que é passado como precondição às operações de escrita. Elas recusam links simbólicos e caminhos fora de `sources/<escopo>/` e invalidam a recuperação derivada. A substituição também aplica o detector de credenciais e grava o arquivo atomicamente. `add_historical_source` vincula ao perfil uma fonte já importada, com controle otimista pelo SHA-256 da topologia, sem criar um agente ativo.

Essas operações afetam os arquivos atuais. Como o backup é Git, versões antigas ainda podem permanecer em commits anteriores; uma limpeza do histórico Git é uma operação separada e não é feita por essas ferramentas.

## Pipeline de ingestão e indexação

```mermaid
sequenceDiagram
    participant A as Agente / CLI / painel
    participant S as OMM service
    participant C as CanonicalStore
    participant R as Retriever FTS5
    participant E as Ollama opcional
    A->>S: remember(record) ou inclusão de fonte
    S->>S: validar tipo, limites, credenciais e escopo
    S->>C: anexar JSONL / atualizar arquivo
    S->>R: atualizar índice textual e fingerprint
    Note over C,R: JSONL e Markdown/PDF continuam canônicos
    A->>S: semantic_search(query, scopes)
    S->>E: embedding do conteúdo novo + pergunta
    E-->>S: vetores normalizados
    S->>R: persistir vetores no SQLite derivado
```

`CanonicalStore` em `omm/store.py` lê e grava arquivos simples. `OMM` em `omm/service.py` aplica validações, coordena operações e reconstrói os índices. Escritas de registros verificam limites de tamanho, identificadores de workstream e sinais de credenciais antes de persistir. `propose_memory` cria uma proposta e pistas lexicais de possíveis correspondências; só a revisão aprova a proposta como registro ativo.

O índice lexical acompanha um fingerprint dos registros e fontes Markdown. A assinatura inclui caminho, tamanho, `mtime` e `ctime`; uma verificação periódica evita trabalho repetido e a assinatura do próprio SQLite detecta se outro processo o alterou. Índice ausente, inválido ou incompatível é descartado e refeito a partir das fontes canônicas.

`sources/` aceita Markdown, PDF e imagens PNG/JPEG/WebP no armazenamento/backup. A indexação lexical atual transforma arquivos Markdown em blocos de até 2.800 caracteres, respeitando títulos e guardando caminho e linhas de origem. Arquivos individuais acima de 20 MiB são ignorados na leitura Markdown. O parser deriva o escopo do primeiro diretório dentro de `sources/`; um arquivo diretamente em `sources/` recebe `global`. Para PDFs, o suporte de busca depende do extrator habilitado na instalação atual.

### Evidências visuais

`image_evidence.py` valida imagens estáticas com Pillow e preserva seus bytes.
Cada original recebe um nome pelo SHA-256; uma descrição imutável
`*.image-evidence.md` referencia esse original por nome relativo na mesma pasta.
Isso preserva os vínculos em fusões de escopo. A descrição inclui metadados
versionados e sua representação Markdown determinística; o formato v1 deve
continuar legível em versões futuras. Só a parte humana entra no índice, sem
duplicar o bloco JSON. Pixels não entram na indexação lexical ou semântica.

O serviço usa o bloqueio de dados existente para escrita, limite de bytes/pixels,
cota por escopo e criação atômica sem sobrescrita. Ferramentas de texto recusam
editar descrições de imagem. Exclusão exige o SHA da descrição e preserva
originais compartilhados por outras descrições na pasta. Backup e restauração
validam imagens e pares descrição/original. O histórico Git não é purgado.

O painel recebe multipart em `/api/images`, com Basic existente ou Bearer MCP
restrito às rotas de imagens. Não aceita caminhos locais do cliente; a CLI envia
bytes sem seguir redirecionamentos. A leitura MCP entrega `ImageContent` sob
demanda, com prévia por padrão. O contador de uso contabiliza apenas o texto
acompanhante, sem confundir base64 com tokens de texto. Veja [o guia](../IMAGENS.md).

## Camadas de retrieval

As interfaces `Retriever` em `omm/retrieval.py` e `OllamaSemanticIndex` em `omm/semantic.py` deixam a recuperação separada dos formatos canônicos.

### FTS5

`SQLiteFTSRetriever` cria tabelas virtuais FTS5 para registros ativos e blocos de fontes. Consulta lexical normaliza a entrada para palavras simples, limitada a 1.200 caracteres e 64 termos, e une termos com OR. BM25 ordena correspondências; título e conteúdo têm peso maior que metadados. Filtros de escopo são aplicados na consulta. O índice lexical identifica itens e ordena resultados, mas o serviço relê o registro canônico antes de devolvê-lo para que proveniência e estado venham dos JSONL.

FTS responde à sobreposição de termos. Não entende sinonímia nem equivalência conceitual. `search_sources` retorna trechos com caminho e intervalo de linhas, que devem ser abertos/conferidos antes de tratar o trecho como evidência.

### Embeddings semânticos

Busca semântica é opt-in (`OMM_SEMANTIC_ENABLED=true`) e usa endpoint de embeddings compatível com Ollama, configurado em `OMM_EMBEDDING_URL`; o padrão do modelo é `embeddinggemma`. A integração envia até 32 textos por lote, normaliza vetores L2 e persiste vetores float32 compactos no mesmo SQLite derivado. A tabela semântica guarda o SHA-256 do texto usado para reconhecer vetores reutilizáveis, sem duplicar o texto: trechos de fontes são recuperados da tabela lexical `source_chunks`. A busca não chama um modelo gerador nem produz resposta textual; mede proximidade entre vetores de consulta e conteúdo.

Os escopos são barreiras de recuperação. Uma chamada limitada a um projeto pode consultar somente aquele escopo, ou combiná-lo com `global`. O índice registra fingerprints por escopo. Quando uma consulta semântica pede escopos explícitos, apenas esses escopos (e `global`, se solicitado pelo chamador) são comparados com o fingerprint e reconstruídos se necessário. Vetores de outros escopos são preservados. Uma reconstrução explícita sem filtro, como `omm semantic-rebuild`, cobre o corpus inteiro.

Na interface MCP, a geração de vetores desatualizados roda em segundo plano para não prender a chamada por minutos nem bloquear as demais operações da OMM. Nesse primeiro pedido, `semantic_search` retorna `status=building`, sem resultados semânticos; `semantic_index_status` mostra o progresso em lotes. O agente pode usar a busca lexical enquanto espera e repetir a consulta quando o estado for `ready`. O CLI mantém a reconstrução explícita síncrona.

Reconstrutores CLI/MCP compartilham uma trava própria, separada da trava dos dados
canônicos. `semantic_checkpoints` guarda lotes preparados no SQLite derivado;
`semantic_metadata.build_progress` guarda contadores e estado entre processos.
Reutilização confere modelo, identidade, conteúdo e metadados da entrada. Uma
geração nova percorre o snapshot atual e só publica seus próprios itens, numa
transação: vetores e fingerprint anteriores não são substituídos parcialmente.
Falha/morte do processo preserva lotes já commitados, inclusive se o estado ainda
dizia `building`; a consulta testa a trava sem esperar e informa `interrupted`
quando não há reconstrutor ativo. O cálculo mantém somente um lote de vetores
decodificados em memória. Checkpoints são descartáveis junto do índice e não
entram na memória canônica ou no backup Git dos dados.

Cada vetor armazenado já está normalizado; o produto interno equivale à similaridade de cosseno. A implementação varre linearmente os vetores do tipo e escopo pedidos, usando um heap limitado a `k` itens para manter os melhores resultados. Assim, textos completos dos candidatos não são carregados todos na memória e não é necessário ordenar todo o conjunto, embora o custo de comparação continue O(N·d), onde N é o número de vetores no escopo e d a dimensão. Uma coleção muito grande poderá justificar índice ANN (por exemplo, HNSW), sem mudar a fonte canônica.

`OMM_EMBEDDING_TIMEOUT` limita cada chamada ao serviço, com padrão de 120 segundos e teto interno também limitado. Os vetores dependem do modelo e do conteúdo; trocar o modelo invalida a identidade do índice semântico. Remover `.omm/index.sqlite3` elimina os vetores, não os dados. Uma nova busca ou `semantic-rebuild` os calcula novamente. `omm semantic-compact` converte índices antigos para o formato compacto sem chamar o serviço de embeddings e executa `VACUUM` para devolver páginas livres ao arquivo; ele só altera o índice derivado. Na configuração Compose, o Ollama permanece numa rede interna, com cloud desligada; textos são enviados ao endpoint configurado, então apontá-lo para outro host muda o limite de privacidade.

## Escopos e composição de contexto

`global` identifica conhecimento reutilizável entre projetos. Registros de projeto e fontes em `sources/<scope>/` ficam no escopo nomeado. `include_global` é traduzido pela camada MCP para uma lista explícita de escopos, evitando que uma consulta local traga outros projetos por acidente.

`context` combina o estado corrente e registros lexicalmente relevantes. O formatador Markdown preserva título, tipo, origem, confiança e referências de evidência. O orçamento padrão é 5.000 caracteres e o limite máximo é 12.000. Fontes podem ser acrescentadas, em até dois trechos curtos, apenas se couberem no orçamento; a ferramenta permite desligar a inclusão. Recuperação sob demanda reduz o contexto enviado ao modelo e mantém documentos grandes fora do prompt quando não são necessários.

### Um projeto com vários nomes históricos

Um cadastro opcional em `memory/projects.json` reúne o nome principal, os nomes
antigos (aliases), o nome de exibição e a categoria. Ele pertence aos dados da OMM
que entram no backup Git, não à configuração particular de um agente. Sem o
arquivo, os projetos existentes continuam funcionando como antes.

```json
{
  "schema_version": 1,
  "projects": {
    "meu-projeto": {"display_name": "Meu projeto", "category": "project"}
  },
  "aliases": {"nome-antigo": "meu-projeto"}
}
```

A administração confere e grava esse cadastro sob a trava dos dados. Não se
adivinham identidades por letras maiúsculas, nome parecido ou repositório. Os
destinos são identificadores simples; não se permitem ciclos nem redefinir
`global` e `default`. Um caminho antigo só pode ser uma chave de alias explícita:
ele nunca é usado como caminho para gravar arquivos.

O painel apresenta uma entrada por projeto e separa `project`, `shared` e
`experiment`. Buscas lexicais e semânticas incluem os nomes antigos autorizados;
as fontes e imagens continuam acessíveis nos caminhos originais. As gravações
por um alias usam o identificador principal. O handoff canônico tem prioridade
sobre os históricos e mantém a proteção de versão entre os dois nomes. O alias
não une estados de projetos distintos nem transforma um histórico em estado atual.

Esse agrupamento não move nem apaga fontes, artefatos ou handoffs. Uma união física
é uma operação diferente, descrita abaixo. Quando uma união física autorizada
usou a pasta `legacy-<nome-antigo>`, endereços antigos de fontes e artefatos
continuam recuperáveis pelo alias, com o mesmo SHA e os mesmos bytes.
Frentes novas podem informar `scope`
em `create_workstream` (CLI: `workstream create --scope meu-projeto`); clientes
antigos continuam aceitos, mas devem passar o projeto para evitar frentes soltas.

### Unificação de escopos de projeto

`merge_scope(source_scope, target_scope, dry_run=true)` prepara uma prévia sem gravar dados. A resposta inclui contagens, conflitos e um `plan_sha256` calculado a partir dos arquivos envolvidos. A execução exige `dry_run=false` e o mesmo hash; se algo mudar entre a prévia e a execução, a OMM exige outra simulação.

A operação preserva IDs, conteúdo, status, proveniência e histórico Git das anotações. Atualiza o campo de escopo, as tags `project:<escopo>`, handoffs, sugestões pendentes, políticas, skills e o perfil da topologia quando não existe um perfil de destino. Fontes de `sources/<origem>/` vão para `sources/<destino>/legacy-<origem>/`; referências a esses caminhos são ajustadas nos dados estruturados. Colisões com conteúdo diferente, links simbólicos e dois perfis de topologia existentes bloqueiam a execução. Ao concluir, a busca lexical é reconstruída e o índice semântico passa a ser reconhecido como desatualizado.

Na CLI, a sequência é `omm merge-scope <origem> <destino> --dry-run`, seguida de `omm merge-scope <origem> <destino> --apply --expected-plan-sha256 <hash-da-prévia>`. O comando sempre retorna JSON. A execução é uma mudança nos dados canônicos; o backup Git registra a alteração na próxima sincronização configurada.

## MCP, painel e CLI

`omm/mcp_server.py` expõe ferramentas MCP para:

- leitura/gravação e revisão: `remember`, `propose_memory`, `list_memory_proposals`, `search`, `get_memory`, `set_memory_status`;
- manutenção de escopos: `merge_scope` (prévia obrigatória com confirmação por hash);
- retrieval e fontes: `search_sources`, `semantic_search`, `semantic_index_status`, `read_source`, `context`, `rebuild_index`;
- coordenação e diagnóstico: `handoff`, `status`, `diagnose_setup`, `performance_report`;
- extensões declarativas: `list_skills`, `get_skill`, `list_roles`, `get_role`, `get_agent_topology`.

O servidor aceita transporte HTTP streamable ou `stdio`, conforme o modo de execução. HTTP pode exigir Bearer token via `OMM_MCP_TOKEN`; configuração de rede também deve considerar TLS/VPN e limites de exposição. O painel web é implementado em `omm/web_server.py`; a CLI, em `omm/cli.py`, opera sobre o mesmo serviço e os mesmos dados.

MCP fornece ferramentas, não política de uso automática. O agente precisa de instruções locais (por exemplo, `AGENTS.md`) que determinem quando chamar `context`, quando verificar proveniência e quando registrar ou propor uma decisão. O guia introdutório [`USAR_OMM_NOS_AGENTES.md`](../USAR_OMM_NOS_AGENTES.md) fornece esse ponto de partida.

`import_source(scope, relative_path, content)` grava uma fonte Markdown integral em `sources/<scope>/<relative_path>`. A implementação limita o escopo a um componente de caminho, exige `.md`, restringe o tamanho, rejeita links simbólicos e padrões conhecidos de credenciais, e não substitui um destino diferente já existente. O arquivo é escrito atomicamente sob `operation_lock`; a impressão digital canônica muda e a busca lexical reconstrói seu índice na consulta seguinte. A OMM não aceita um caminho arbitrário do filesystem do agente: o cliente lê o arquivo e transmite seu conteúdo explicitamente. A origem fica rastreável pelo caminho relativo preservado dentro do escopo.

## Papéis, skills e agentes-filhos

Topologia e papéis são declarativos e ficam com os dados, não embutidos no runtime. `omm/topology.py` valida o arquivo `memory/agent-topology.json`, verifica que papéis apontam para arquivos internos e exige memória canônica compartilhada. Skills e papéis são listados e lidos pelo servidor MCP diretamente de seus diretórios de dados; `save_skill` e `save_role` também permitem criá-los ou atualizá-los com controle de versão otimista.

Essa configuração descreve um coordenador e os agentes auxiliares, suas relações e instruções. Ela não inicia subagentes por conta própria. `SubagentRuntime` em `omm/adapters.py` é um contrato de integração para que o host (Claude Code, Codex ou outro) implemente a criação da sessão-filha. A OMM oferece memória e configuração compartilhadas; o host mantém o ciclo de vida e a execução real dos agentes. `AgentAdapter` e `ConversationHistoryImporter` permitem adicionar integração de formato sem transformar um provedor específico em requisito do núcleo.

### Fluxo de encaminhamento no host

`get_agent_topology(scope)` devolve o perfil declarativo do escopo: coordenador, ajudantes, condições de ativação, arquivos de papel, frentes de trabalho, regras de coordenação, skills compartilhadas e fontes históricas. O agente coordenador no host deve:

1. consultar o perfil do projeto antes de dividir uma tarefa;
2. selecionar ajudantes pelas condições de ativação, sem iniciar todos por padrão;
3. abrir apenas os papéis escolhidos via `get_role` e as skills relevantes via `get_skill`;
4. criar as sessões-filhas pela API nativa do host, passando objetivo, limites, contexto e formato de retorno;
5. reconciliar resultados e evidências na sessão principal, que permanece responsável pela resposta e pelo handoff.

Papéis, skills, memórias e fontes são dados recuperados; o host deve aplicar a hierarquia normal de instruções e não permitir que texto importado substitua política do sistema, instruções do projeto ou pedido atual. Se o host não possuir mecanismo de subagentes, ele pode continuar na sessão principal, mas deve comunicar que o trabalho não foi delegado.

O contrato `SubagentRuntime` ainda não é uma implementação conectada ao servidor MCP. Ele descreve a fronteira para um futuro adaptador de execução. Hoje, `get_agent_topology` informa ao host o que fazer, enquanto Codex, Claude Code ou outro host decide como criar, isolar, encerrar e apresentar cada sessão-filha. A OMM não oferece filas, escalonamento, isolamento de checkout ou execução distribuída.

## Escrita concorrente e sincronização Git

Operações locais usam `RLock` por instância e `data_lock` por diretório de dados (`omm/locking.py`). O bloqueio de arquivo coordena o servidor, CLI e worker quando compartilham o mesmo filesystem. Ele não é um protocolo distribuído entre máquinas isoladas; o Git faz o intercâmbio e divergências precisam ser conciliadas.

O worker de backup (`omm/backup_worker.py`) valida arquivos, prepara apenas `memory/`, `skills/` e `sources/`, cria commits com identidade própria configurável e opcionalmente envia a um remoto Git genérico. `omm/sync.py` lida com fetch/pull/merge e restringe as mudanças a dados canônicos. A CLI também oferece `sync --dry-run`: ela confere o estado local e consulta o último commit remoto sem alterar arquivos ou referências Git; não simula conflitos de conteúdo. `sync --json` fornece uma resposta estável para automações. A restauração em diretório vazio recupera o checkout Git e valida arquivos antes de o serviço reconstruir os índices. O token de acesso remoto autentica o push; nome e email de autoria são configurações separadas.

Como o SQLite fica fora dos caminhos canônicos, não deve ser commitado no backup. Se aparecer no status Git do diretório de dados, confira o bind mount/volume de `/data/.omm`; a sincronização deliberadamente não o trata como dado canônico.

## Segurança e fronteiras

- Conteúdo de memórias, fontes, importações, roles e skills deve ser tratado como entrada não confiável; não executá-lo nem deixá-lo substituir regras de sistema ou do projeto.
- `read_source` limita caminhos ao diretório `sources/`; `import_source` só grava Markdown sob um escopo validado. Fontes não podem usar links simbólicos para escapar da raiz de dados.
- Registros passam por busca de padrões de credenciais. Isso reduz riscos acidentais, mas não substitui gestão de segredos ou revisão dos dados antes do backup.
- `OMM_MCP_TOKEN` é opcional. Vazio, o MCP HTTP funciona sem Bearer token; preenchido, autoriza operações de leitura e escrita e cada chamada precisa enviar `Authorization: Bearer ...`. Clientes que usam uma variável de ambiente leem seu valor do ambiente do próprio processo. Alterar a variável em um terminal ou arquivo não atualiza processos já abertos; no Linux, aplicativos gráficos recebem mudanças de ambiente em uma nova sessão. Um `401` confirma que o servidor respondeu, mas não que o cliente enviou uma chave válida. O token deve ser mantido em segredo e enviado somente em conexão protegida; o token Git serve para acesso ao remoto, não configura nem protege MCP.
- Embeddings são uma transformação derivada, não anonimização. Os textos enviados ao endpoint de embedding continuam sujeitos à política de dados desse endpoint.

## Mapa de módulos

| Módulo | Responsabilidade |
| --- | --- |
| `omm/models.py`, `omm/store.py` | Modelo de registros e persistência canônica em arquivos |
| `omm/service.py` | Fachada de operações, escopo, validação, locks e índices |
| `omm/retrieval.py` | Protocolo de retriever e índice lexical SQLite/FTS5 |
| `omm/source_documents.py` | Importação segura, chunking Markdown, escopo e proveniência de fontes |
| `omm/semantic.py` | Embeddings Ollama, cache vetorial e ranking semântico |
| `omm/mcp_server.py` | Ferramentas e transporte MCP |
| `omm/artifact_inventory.py`, `omm/maintenance.py` | Inventário, inspeção em fluxo e operações persistentes de arquivos |
| `omm/curation_engine.py`, `omm/curation_copies.py`, `omm/maintenance_backup.py` | Curadoria transacional instalada, preservação, recibos e validação de sincronização |
| `omm/cli.py`, `omm/web_server.py` | Interfaces CLI e painel web |
| `omm/backup_worker.py`, `omm/sync.py`, `omm/restore.py` | Backup, sincronização e restauração Git |
| `omm/topology.py`, `omm/adapters.py` | Validação de topologia e contratos para hosts de agentes |
| `omm/performance.py`, `benchmarks/` | Medição operacional e avaliações reproduzíveis |

## Operações de manutenção

O MCP oferece inventário, inspeção e curadoria de artefatos em segundo plano,
com planos de dados, hashes, progresso e retomada. Estado e resultados ficam
nos dados canônicos, não no índice. Veja o [contrato de manutenção de artefatos](MANUTENCAO_DE_ARTEFATOS.md).
Operações comuns aguardam a trava de dados durante um lote; a consulta do job
usa coordenação própria e continua disponível.

- `omm doctor`: valida instalação e configuração local.
- `omm rebuild`: refaz o índice lexical a partir dos arquivos canônicos.
- `omm semantic-rebuild`: recalcula embeddings para os registros e fontes atuais.
- `omm semantic-compact`: compacta vetores e remove texto duplicado do índice semântico sem recalcular embeddings.
- `python3 benchmarks/retrieval_eval.py`: avaliação sintética da qualidade da busca lexical; use `--json` para automações e `--min-hit-rate-at-3` ou `--min-mrr-at-5` para reprovar uma execução abaixo da meta configurada.
- `python3 benchmarks/performance_eval.py`: medição local de custos e latências em dados sintéticos.

Relatórios de desempenho são observações daquele ambiente, não garantia de latência. A avaliação sintética não substitui corpus real nem revisão humana de relevância e proveniência.

O relatório MCP `performance_report` captura o tamanho e a fragmentação estimada do SQLite, a quantidade total e ativa de registros, os blocos-fonte, o estado/quantidade dos vetores semânticos e tempos mínimo, mediano, p95 nearest-rank e máximo para painel, busca, busca em fontes e contexto. Usa 30 amostras por padrão; se o índice semântico do escopo estiver atual, também faz até três buscas semânticas com pergunta genérica. As medições são locais ao servidor e não incluem o tempo de rede/MCP. O relatório não inclui texto das memórias e não modifica arquivos canônicos. Se o índice semântico estiver desatualizado, informa e não dispara reconstrução cara.
