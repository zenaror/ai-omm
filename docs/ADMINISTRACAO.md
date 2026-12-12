# Administração pelo MCP

O ADM administra os dados pela conexão. Não é preciso copiar scripts para o servidor.
A OMM não recebe shell, acesso ao Docker ou comandos enviados pelo cliente.

## Acesso

Instalações existentes continuam com acesso compartilhado. Para separar operações
administrativas, configure no painel de implantação `OMM_MCP_TOKEN` para agentes
e `OMM_MCP_ADMIN_TOKEN` para o ADM, distintos e com pelo menos 32 caracteres.
Conecte o ADM com seu próprio token. Não grave tokens na memória ou nas fontes.
A separação é opt-in, vale para as ferramentas MCP protegidas, não cria
isolamento por projeto e não substitui o login administrativo do painel.
Com a separação ativa, stdio não recebe automaticamente a autorização ADM.

Se você usa o ChatGPT pelo túnel MCP, conecte o aplicativo OMM à versão
atualizada do servidor. Para limpeza, confira se o assistente vê
`prepare_artifact_curation`, `apply_artifact_curation` e `get_maintenance_job`.
Se essas ferramentas estiverem ausentes, confira a versão instalada e
reconecte o aplicativo. Se a operação pedir acesso ADM, use uma conexão
administrativa. Guarde a chave na configuração da conexão.

## Gestão

- `admin_list_memories`, `admin_delete_retracted_memory` e
  `admin_review_proposals`: inventário, retirada já confirmada por SHA e
  revisão de sugestões autorizadas pela pessoa.
- `admin_list_sources`: inventário paginado independente da busca.
- `admin_read_catalog`, `admin_write_catalog`: projetos, aliases e agentes;
  simule e confira o SHA antes de gravar.
- `admin_list_imports`, `admin_read_import`, `admin_list_handoffs`:
  leitura paginada dos históricos. Se a fotografia mudar, reinicie a página.
- `admin_stage_history`, `admin_review_history`: preparação e revisão de novos
  lotes históricos nativos ou legados ainda não aplicados; uma aprovação
  interrompida retoma os mesmos IDs. Lotes legados com sessão/origem já presente
  exigem conciliação, para evitar duplicar registros de uma aprovação antiga.
- `admin_retire_registry`: consulta referências literais antes de remover
  skills ou papéis. Referências antigas podem bloquear por prudência; não
  há garantia de que o texto capture consumidores externos ao acervo.
- `admin_copy_source`: copia Markdown, mantendo o original e sem sobrescrever.
  Revise referências relativas antes de retirar a origem.
- `admin_source_references` procura caminhos, nomes e hashes em textos.
  `admin_move_source` confere o destino e só retira a origem sem referências
  textuais detectadas, depois da revisão explícita dos links relativos. Pode
  retomar uma cópia exata já criada. Se houver consumidores, copie, ajuste-os
  com SHA e reavalie; referências históricas podem justificar manter a origem.
  Não há promessa de descobrir referências externas ou binárias.
- `admin_list_source_versions`, `admin_restore_source`: recuperação seletiva
  de Markdown comum do histórico Git local. Simule, confira os dois hashes e
  aplique. Não substitui recibos de curadoria, não reescreve commits.
- `admin_integrity`: validação dos dados e do SQLite descartável, o banco da busca.
  Leia `diagnostics.items` para ver o tipo e o caminho de cada problema.
  Use `next_offset` para abrir a próxima página.
- `admin_backup_status`, `admin_preview_sync`: recibo e simulação do remoto
  configurado pelo operador. A simulação separa os problemas dos dados das
  mudanças locais. Use `changes_offset` para paginar os caminhos alterados.
- `admin_start_operation`, `admin_operation_status`: manutenção confirmada
  de índices, backup local e sincronização. Identificadores não são reutilizados
  para outro pedido. Uma queda exige conferir o resultado antes de nova execução.
  Recibos gerais ficam no volume local do índice.
- `admin_list_legacy_stages`, `admin_retire_superseded_stage`: qualifica resíduos
  de lotes large-v1 substituídos, com os planos de dados original e sucessor.
  Só retira núcleo inicial gerado, sem originais retidos nem publicação, quando
  o recibo e todo o núcleo do sucessor estão verificados.
- [Gestão de arquivos](GESTAO_DE_ARQUIVOS.md): curadoria, inspeção, pausa e retomada.

Se uma curadoria interrompida bloquear o backup, consulte seu estado com
`get_maintenance_job` e retome com `resume_maintenance_job`. Quando a
curadoria terminar, você pode pedir novo backup pelo MCP ou aguardar o próximo
horário configurado. A atualização automática do backup ao iniciar a OMM
também preserva a versão local se a versão recebida tiver uma curadoria parcial
ou voltar atrás em uma operação já registrada.

## Resolver um cache legado que bloqueia o backup

1. Use `admin_integrity` e `admin_list_legacy_residues` no escopo afetado.
   A listagem distingue um cache antigo, um estágio de curadoria e os
   controles nativos protegidos. Para arquivos comuns, use `admin_list_sources`.
2. Use `admin_quarantine_legacy_cache` com o nome do cache e o identificador
   de uma curadoria concluída. Por padrão, a ferramenta simula. Ela exige que
   a curadoria cubra todos os pacotes do cache e confere seus recibos e
   arquivos preservados. Se houver uma atividade em execução ou se o cache
   contiver entradas inesperadas, o original fica onde está.
3. Com aprovação, repita com o SHA conferido, `dry_run=false` e `confirmed=true`.
   A OMM grava e confere a cópia antes de retirar o original. Use os mesmos
   parâmetros se a operação for interrompida. O recibo identifica a cópia,
   que acompanha o backup e pode ser recuperada com
   `admin_read_quarantined_cache`. O conteúdo é devolvido em trechos codificados.
4. Rode `admin_integrity` e `admin_preview_sync` novamente. Então, se
   autorizado, sincronize e faça o ensaio de recuperação descrito abaixo.

O fluxo atende ao cache de reconciliação de lotes antigos já substituídos
por uma curadoria verificável. Estágios de transação têm um fluxo próprio.
Inventários de inspeções concluídas continuam disponíveis para leitura,
verificação de membros e backup.

## Preservar uma inspeção antiga recusada

Uma versão antiga podia guardar um pedido antes de recusar seu formato. O
backup pode preservar esse histórico quando a tentativa já falhou, não alterou
dados e não deixou processo ativo, resultado ou inspeção parcial. O registro
continua marcado como falha; seus arquivos e sua identificação não são editados.

A exceção aceita campos obrigatórios ausentes ou o campo de tamanho legado
`bytes` junto de `path` e `sha256` válidos. Nesse segundo caso, `bytes` deve ser
um inteiro de 1 a 8.388.608. Ele é uma declaração histórica, não uma medição
conferida do arquivo. Outros campos extras, valores inválidos e estados de
trabalho em andamento continuam bloqueados. Pedidos novos ainda devem usar
somente os campos documentados pela ferramenta de inspeção.

## Conferir uma recuperação

`admin_list_backup_versions` lista revisões do Git local, sem alterar o remoto.
Use `admin_start_operation` com `operation=verify_backup`, a revisão completa,
um identificador de pedido novo e confirmação. A operação lê todos os objetos
canônicos da revisão, verifica seus hashes e formatos, reconstrói a busca
textual em uma cópia isolada e devolve um recibo. Não substitui a memória ativa,
não baixa uma revisão do remoto e não declara que o servidor foi restaurado.
A cópia usa espaço temporário no volume do índice e é retirada ao terminar;
se a aplicação cair, confira o recibo e use `admin_discard_backup_check`
para retirar apenas essa área descartável. Espaço insuficiente bloqueia o ensaio.

## Configurações sem terminal

Use `admin_read_settings` para conferir a configuração e o SHA.
`admin_write_settings` recebe o objeto completo de substituições, o SHA atual
e `dry_run` (verdadeiro por padrão). Campos aceitos: `artifact_quota_mib`,
`image_quota_mib` (zero desliga a cota), `backup_schedule` (cinco campos cron),
`backup_timezone` (nome do fuso, como America/Sao_Paulo), `backup_paused`
(verdadeiro ou falso). Omitir um campo volta à configuração de implantação.
A cota nova vale para envios posteriores; não apaga arquivos existentes.
O worker de backup já habilitado lê a agenda e a pausa a cada 30 segundos,
sem interromper backup em execução. Habilitar o container, credenciais, URL,
permissão de envio remoto e configuração da busca semântica continuam na
implantação. As substituições são dados canônicos e entram no backup.
Nunca envie credenciais por essas ferramentas.

## Limites

A administração ainda não é integral. Faltam fluxos seguros de restauração
completa de um backup em instância ativa, conciliação de importações legadas parcialmente aplicadas,
reescrita automática de todas as referências na movimentação, configuração dinâmica de
serviços fora das cotas e agenda, e recuperação de transações legadas fora do caso inicial comprovadamente substituído.
Instalação, atualização dos containers, recuperação de serviço indisponível
e credenciais de implantação continuam no painel de infraestrutura.


Quando um cache legado aparecer como `preserve_unknown`, veja o campo
`diagnostic` em `admin_list_legacy_residues`. Ele indica a categoria da
recusa, como arquivo ilegível, identidade divergente ou formato
desconhecido. Quando o arquivo pôde ser lido, o inventário também mostra
o tamanho e o SHA-256. O relatório omite o conteúdo do cache e mantém a
proteção da quarentena.
