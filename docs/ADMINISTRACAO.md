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
  lotes históricos nativos; uma aprovação interrompida retoma os mesmos IDs.
- `admin_retire_registry`: consulta referências literais antes de remover
  skills ou papéis. Referências antigas podem bloquear por prudência; não
  há garantia de que o texto capture consumidores externos ao acervo.
- `admin_copy_source`: copia Markdown, mantendo o original e sem sobrescrever.
  Revise referências relativas antes de retirar a origem.
- `admin_list_source_versions`, `admin_restore_source`: recuperação seletiva
  de Markdown comum do histórico Git local. Simule, confira os dois hashes e
  aplique. Não substitui recibos de curadoria, não reescreve commits.
- `admin_integrity`: validação dos dados e do SQLite descartável.
- `admin_backup_status`, `admin_preview_sync`: recibo e simulação do remoto
  configurado pelo operador.
- `admin_start_operation`, `admin_operation_status`: manutenção confirmada
  de índices, backup local e sincronização. Identificadores não são reutilizados
  para outro pedido. Uma queda exige conferir o resultado antes de nova execução.
  Recibos gerais ficam no volume local do índice.
- `admin_list_legacy_stages`, `admin_retire_superseded_stage`: qualifica resíduos
  de lotes large-v1 substituídos, com os planos de dados original e sucessor.
  Só retira núcleo inicial gerado, sem originais retidos nem publicação, quando
  o recibo e todo o núcleo do sucessor estão verificados.
- [Gestão de arquivos](GESTAO_DE_ARQUIVOS.md): curadoria, inspeção, pausa e retomada.

## Limites

A administração ainda não é integral. Faltam fluxos seguros de restauração
completa de um backup em instância ativa, revisão de importações legadas,
movimentação com reescrita de todas as referências, configuração dinâmica de
serviços, e recuperação de transações legadas fora do caso inicial comprovadamente substituído.
Instalação, atualização dos containers, recuperação de serviço indisponível
e credenciais de implantação continuam no painel de infraestrutura.
