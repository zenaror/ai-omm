# Contrato de manutenção de artefatos

Este documento descreve a API instalada. O [guia de uso](../GESTAO_DE_ARQUIVOS.md)
explica o fluxo para quem usa a OMM. Os exemplos usam um projeto inventado.

## Arquitetura

`artifact_inventory.py` mede arquivos e percorre pacotes em fluxo. `maintenance.py`
mantém operações persistentes e executa o trabalho em segundo plano.
`curation_engine.py` preserva objetos de pacotes antes de retirar recipientes
históricos. `curation_copies.py` retira cópias comprovadas de objetos preservados.
`maintenance_backup.py` valida os registros canônicos antes de backup e sincronização.

Serviço e MCP chamam funções instaladas. Não há carregamento de Python enviado,
shell remoto ou caminho de saída arbitrário recebido do cliente. Nome e SHA de
script em um plano antigo são apenas identidade de dependência.

## Inventário e inspeção

`storage_report(scope=null)` mede `memory`, `skills` e `sources`, sem seguir links
nem contar o mesmo inode duas vezes. Com `scope`, mede `sources/<scope>`.
`list_artifacts(scope, cursor=null, limit=50)` pagina descritores e tamanhos.
`blob_hash_verified=false` informa que a listagem não percorreu o blob inteiro.

Entrada de `inspect_artifact_archive`:

```json
{
  "scope": "meu-projeto",
  "parts": [
    {"path": "sources/meu-projeto/artifacts/<id>.artifact.md", "sha256": "<sha-do-blob>"}
  ],
  "archive_sha256": "<sha-das-partes-concatenadas>",
  "archive_bytes": 12345,
  "format": "tar.gz"
}
```

Cada parte pode incluir `descriptor_sha256`. A ordem é significativa. Os três
formatos aceitos para inspeção são `tar`, `tar.gz`, `tar.xz` e `zip`. A inspeção confere partes,
arquivo completo, fim da compressão, fim do TAR e SHA de cada membro regular.
Nomes repetidos, absolutos ou com `..` são somente metadados. Nenhum membro é
extraído para esse caminho e links não são seguidos.

Use `get_maintenance_job` com `members_offset` e `members_limit` entre 1 e 200
depois da conclusão. O inventário usa um ordinal `index` para distinguir nomes
repetidos. Para obter conteúdo, envie `read_archive_member` com `inspection_id`,
`member_index`, `expected_sha256`, `offset` e `max_bytes` de 1 a 262144.
A chamada inicia outro job. Ao concluir, consulte-o com `include_result=true`.
O resultado contém Base64, SHA do trecho e posição seguinte. A leitura verifica
novamente o pacote completo, mesmo para devolver uma janela pequena.

Limites padrão: 100 GiB de pacote, 256 GiB de conteúdo descomprimido, 100 mil
partes, 1 milhão de membros, 512 MiB de inventário, 16 MiB de cabeçalhos adicionais
e 256 MiB para o decodificador XZ. TAR esparso e fluxos GZIP/XZ concatenados
são recusados. Os limites internos podem ser reduzidos nos testes.

## Transporte de plano

O cliente monta JSON, opcionalmente comprime como GZIP, divide em partes de até
8 MiB e envia cada parte por `upload_artifact`. A representação Base64 deve ser
produzida por código no cliente, não transcrita pelo modelo. Depois chama
`prepare_artifact_curation(scope, plan_parts, encoding="json.gz")`.

`plan_parts` contém somente `path` e `sha256` de cada artefato, em ordem. São
aceitas até 16 partes, 32 MiB de transporte e 128 MiB de JSON descomprimido.
O plano e suas partes precisam pertencer ao projeto informado.

Envelope do plano:

```json
{
  "schema": "omm-artifact-curation-plan-v1",
  "scope": "meu-projeto",
  "batches": [
    {
      "name": "historical-batch.py",
      "engine": "large-v1",
      "manifest": {},
      "manifest_sha256": "<sha-do-json-canonico-do-manifesto>",
      "script_sha256": "<identidade-historica-da-dependencia>"
    }
  ]
}
```

`manifest` acima é um marcador: deve ser substituído por um manifesto completo.
O envelope aceita de 1 a 100 lotes. Nomes, retiradas e fechamentos não se repetem;
um lote não pode retirar o fechamento necessário a outro. Dependências de cópias
referem lotes `large-v1` anteriores com a identidade exata declarada.

O JSON canônico usa UTF-8, chaves ordenadas, sem espaços entre elementos, sem
escape de caracteres Unicode e sem NaN. O SHA é calculado sem quebra de linha
final. A normalização interna do manifesto não muda sua identidade original.

### Motor `large-v1`

O manifesto `omm-large-retirement-v1` contém:

- `scope`, `batch_id` e `files`: união exata de descritores e blobs, cada um com
  `path`, `sha256`, `bytes` e `kind` igual a `descriptor` ou `payload`.
- `closure`: Markdown técnico já conferido, com `path`, `sha256` e `bytes`.
- `archives`: SHA, tamanho, formato, partes de blobs e todos os membros.
- Cada membro informa `path`, `kind`, `bytes`, `mode` e `disposition` explícito
  `keep` ou `retire`. Arquivos regulares têm SHA; links têm `linkname`.
- `keep_members` corresponde exatamente à seleção preservada. Metadados extras
  conhecidos precisam ser declarados e conservados quando necessários.
- Guardas e consumidores qualificados usam identidade exata; uma permissão
  histórica não autoriza conteúdo novo ou alterado.

O motor constrói um núcleo com objetos preservados, publica-o como artefatos,
confere sua recuperação, move originais para uma área temporária, grava o recibo
no fechamento e só então retira os originais. Cada fase fica registrada.
Falha anterior ao recibo tenta restaurar originais sem sobrescrever conteúdo novo.
Falha posterior usa o recibo e a área temporária para concluir a transação.

### Motor `copies-v2`

O manifesto `omm-text-core-retirement-v2` contém `closure_path`,
`closure_sha256`, `closure_bytes`, `replacement_markdown`, `items`,
`nucleus_script`, `other_batch_scripts` e `required_objects`.

`batch_kind=native_exact_duplicates` também informa `native_pairs` e
`preserved_groups`, para verificar descritores e correspondência integral dos
bytes com objetos já preservados. A modalidade `text_transport` atende arquivos
`part-NNN.md` em diretórios com nomes simples ASCII, sem espaços ou marcação.
Referências relativas, codificação de URL, escapes e entidades são conferidos.
Não é uma operação
genérica para apagar qualquer Markdown. Os exemplos completos e executáveis
estão em `tests/test_curation_engine.py`, com conteúdo inventado.

## Estados, pausa e retomada

`prepare_artifact_curation` inicia validação sem retirada de fontes. Dependências
que só existirão depois de um lote anterior são registradas como pendentes e
conferidas novamente na aplicação. `ready` significa que o plano pode ser
submetido; não autoriza ignorar uma divergência posterior.

`apply_artifact_curation` exige `job_id` e `expected_plan_sha256` da preparação.
`resume_maintenance_job` exige `expected_input_sha256` e retoma o modo salvo.
`pause_maintenance_job` exige `expected_control_sha256`. Essa identidade muda
quando outra execução começa, mas não a cada atualização de progresso.
`state_sha256` identifica o estado completo para conferência e auditoria.

Estados principais: `created`, `queued`, `validating`, `ready`, `applying`,
`inspecting`, `paused`, `needs_resume`, `failed` e `completed`. A consulta pode
apresentar `interrupted` quando não há executor para uma operação em andamento.
`retired_index_pending` e `completed_index_pending` dos motores exigem retomada;
não são sucesso final do job.

A pausa ocorre antes do próximo lote. Um lote já iniciado conclui sua transação.
Inspeções e leituras são operações únicas e não param no meio do fluxo.
A consulta de andamento usa apenas a coordenação curta do estado do próprio job;
leituras comuns de fontes e artefatos aguardam a transação de dados quando necessário.

Resultados de inspeção e leitura estão vinculados aos hashes salvos. A geração
da execução e a trava por job evitam dois executores simultâneos. A trava dos
dados continua protegendo as fases de curadoria e a sincronização.

## Persistência e contabilidade

`sources/<scope>/artifacts/.omm-maintenance/<job_id>` guarda `input.json`,
`state.json`, resultados e coordenação. A gravação de estado é atômica e seguida
de sincronização no disco. O identificador deriva da operação, projeto e SHA
da entrada. Não use esses diretórios como cache descartável.

Os motores reconhecem diários e recibos históricos. Planos antigos precisam ser
convertidos em dados sem alterar os SHAs dos manifestos. Essa conversão não
significa reler ou comprovar os arquivos reais antes da execução no servidor.

`transaction_pending` indica uma transação que ainda exige recuperação.
`data_changes_possible` mantém o histórico de tentativa de aplicação. Uma falha
anterior ao estágio só libera a pendência após conferir todos os originais e o
fechamento pelos hashes previstos. Um erro desconhecido não presume ausência de escrita.

O backup valida o namespace e não aceita arquivos estranhos como se fossem
registros de manutenção. A sincronização confere o estado recebido antes de
aplicar a árvore remota e recusa conflitos ou regressões desses registros.
Um job em andamento ou uma transação pendente impede um snapshot inconsistente.

A contabilidade inclui lotes cuja conclusão foi observada depois da validação,
inclusive quando o recibo terminou antes de uma interrupção do controlador.
Lotes já concluídos na validação não são somados novamente. O saldo é lógico,
desconta o novo núcleo e o crescimento do fechamento, e não mede espaço físico
livre nem atribui exclusões exclusivamente à chamada atual.

## Segurança e implantação

Aplica-se a autenticação MCP existente. Não há ACL adicional por papel ADM.
Autorização humana, planos de outros projetos e pausas continuam sendo respeitados
pelo cliente. O servidor verifica identidade, caminhos, vínculos e transações.

Publicar uma imagem da aplicação não instala essa imagem no servidor de dados.
O processo de implantação existente precisa atualizar o serviço; depois o cliente
reconecta para descobrir as ferramentas. Jobs iniciados por esta versão podem ser
retomados após reinício com seus registros persistentes.
