# Histórico de mudanças

Mudanças que afetam quem usa ou mantém a OMM. O histórico de commits guarda os
detalhes da implementação. O formato segue o [Keep a Changelog](https://keepachangelog.com/pt-BR/).

## [Não lançado]

### Adicionado

- Diagnóstico de uso com resumo opcional e comparação de capturas agregadas.
  Reconhece reenvios, reinício, perda de histórico e limites da medição sem
  presumir economia de créditos. Clientes podem declarar origem e finalidade
  em categorias limitadas; recibos locais de entrega exportam só agregados.

- Fontes podem declarar vigência e referência de fechamento em um cabeçalho
  opcional. Busca e leitura levam um aviso curto junto do trecho, sem alterar
  o relato histórico. Referências respeitam o escopo e avisam sobre caminhos
  ausentes, ciclos, hashes divergentes e limites de conferência.

- Pacotes de evidências agora reaproveitam partes que a OMM já guarda. O
  manifesto permite recuperar os arquivos e conferir seus hashes.
- Fontes, papéis e habilidades podem responder só com a versão conhecida,
  sem repetir o conteúdo. O diagnóstico filtra as métricas por período e
  ferramenta, e separa o espaço ocupado por tipos de memória.

- Handoffs podem ser consultados por campo e SHA, e atualizados parcialmente sem reenviar o estado completo.
- Ferramentas locais enviam e recuperam artefatos por MCP e comparam registros JSONL por ID, retornando recibos curtos sem transcrever arquivos no contexto da IA.

- A OMM confere pacotes ZIP e compara os hashes de vários membros de uma vez.
  A lista de artefatos pode ser filtrada por tamanho ou SHA.
- A administração pode qualificar e retirar caches legados que bloqueiam o
  backup, com simulação e cópia conferida. O diagnóstico mostra os caminhos
  dos bloqueios em páginas menores.

- Administração pelo MCP: inventário de fontes e memórias, cadastro de projetos e
  agentes, revisão de sugestões, histórico paginado, manutenção de índices, backup
  e recuperação seletiva de Markdown. Credencial ADM separada é opcional.

- Gestão de arquivos pela conexão MCP: inventário, inspeção de pacotes, leitura
  de membros e curadoria com plano conferido, progresso, pausa e retomada.
  Operações preservam recibos e reconhecem lotes já concluídos sem repetir a soma.

- Projetos podem ter nomes antigos como atalhos: o painel mostra uma entrada,
  as consultas incluem os históricos e novas gravações usam o nome principal.
  Os históricos e as evidências originais são preservados; endereços antigos
  continuam recuperáveis após uma união física autorizada.
- O filtro separa projetos, conhecimento compartilhado e experimentos. Novas
  frentes de trabalho podem informar a qual projeto pertencem.

- O painel abre documentos por trechos e destaca os arquivos atualizados
  recentemente, separando essa data da criação das anotações.
- O diagnóstico de uso mostra faixas de duração das chamadas, com cobertura
  explícita da medição, e sugere compactação quando há bastante espaço interno livre.

### Consertado

- Pedidos incompletos de inspeção são recusados antes de criar um registro.
  O backup pode preservar registros antigos rejeitados por campos obrigatórios
  ausentes ou pelo campo de tamanho legado `bytes`, sem apagar seu histórico,
  quando não houve alteração de arquivos. Esse tamanho deve ser um inteiro
  válido junto de caminho e SHA completos. Outros campos extras e estruturas
  desconhecidas continuam bloqueados; a inspeção permanece marcada como falha.

- A quarentena de cache legado aceita variações nos campos auxiliares dos
  registros de verificação. A OMM continua conferindo a identidade e os
  recibos da curadoria antes de qualquer retirada.

- Quando a quarentena recusa um cache legado, o inventário mostra a
  categoria da recusa sem revelar o conteúdo do arquivo.

- Consultas repetidas de handoff reaproveitam o estado corrente enquanto o
  histórico permanece igual, reduzindo o tempo de leitura em históricos longos.

- A leitura de anotações pelo MCP agora informa ao cliente quais campos a
  resposta contém. Clientes que leem JSON em texto continuam recebendo
  o mesmo formato, com suporte à leitura por trechos.

- A OMM preserva os dados locais se o backup recebido na inicialização contiver
  uma curadoria incompleta. Se uma curadoria local bloquear o backup agendado,
  a OMM registra a falha e mantém o agendamento ativo.

- Sincronização e recuperação de backups preservam o protocolo HTTP ou HTTPS
  e a porta do servidor ao autenticar, permitindo acesso direto a um Git interno.

- Projetos que têm apenas uma passagem de trabalho ou uma frente cadastrada
  também aparecem no filtro do painel, mesmo sem anotações ou documentos.

- A inicialização recupera transações interrompidas do SQLite quando há um
  diário pendente, preservando os vetores e lotes salvos em vez de reiniciar
  continuamente com erro de banco somente leitura.

- Erros de leitura orientam a descobrir o caminho correto ou ajustar os limites
  do pedido, sem revelar os valores enviados.
- A compactação aguarda uma reconstrução semântica para preservar seus lotes.

- Pequenas alterações de documentos atualizam apenas os trechos afetados na
  busca. Alterações em outro projeto não invalidam a busca semântica do projeto
  já preparado; documentos removidos deixam de aparecer nas consultas.

- O backup confirma o commit remoto após o envio, tenta novamente em falhas
  temporárias e distingue cópia local de backup enviado no painel. A espera
  da rede do backup automático não bloqueia novas memórias.

- O terminal separa os itens reaproveitados dos novos ou recalculados durante
  a preparação da busca semântica, sem sugerir que uma retomada apagou o índice.

- Uma ocupação temporária do banco de busca não é mais tratada como corrupção.
  Isso preserva os lotes semânticos salvos enquanto outra operação usa o banco.

- A preparação da busca semântica salva cada lote concluído e reaproveita o
  trabalho após uma interrupção. O terminal mostra o andamento, que também pode
  ser consultado de outra sessão, e o cálculo usa menos memória para os vetores.

- A reconstrução semântica pelo terminal libera as gravações da OMM enquanto
  calcula os embeddings. Reconstruções simultâneas aguardam em uma trava própria.

- Imagens e arquivos de recuperação deixam de ter cotas totais por projeto
  impostas por padrão. Cotas passam a ser opcionais, configuradas explicitamente;
  zero desativa a cota. O Compose e os exemplos seguem o mesmo padrão.

- Guardar uma memória ou mudar seu status não espera pela reconstrução das
  fontes da busca. Se a busca falhar, o dado salvo continua preservado.

- Aprovar sugestões guarda as decisões sem esperar pela reconstrução de todas
  as fontes da busca. O painel informa quando a busca ainda precisa atualizar
  e mantém um aviso visível se não conseguir carregar os dados.

### Adicionado

- Arquivos de recuperação podem ser guardados pelo MCP com verificação de hash,
  descrição pesquisável e conteúdo separado da busca. O backup confere os originais.
- Leitura exata de fontes em lote, com continuação por caracteres e proteção contra
  mistura de versões durante uma recuperação.
- Diagnóstico agrupa falhas novas de leitura por uma impressão digital dos caminhos,
  sem guardar seus nomes ou o conteúdo das chamadas.

- Envio de imagens pelo MCP, inclusive pela CLI sem acesso ao painel, com
  conferência de integridade e reaproveitamento de imagens já guardadas.

- Diagnóstico separa espera por acesso aos dados, atualização do índice e consulta.
- Avaliação da busca com perguntas dos projetos e respostas esperadas, sem expor
  documentos no relatório.

- Registro de reconstruções lentas da busca nos logs do serviço, sem conteúdo privado.
- Relatório de uso com totais por projeto, evolução diária e operações que mais
  acumularam tempo, para orientar melhorias sem guardar o conteúdo das conversas.

- Imagens como evidência: envio pelo painel ou em lote, descrições pesquisáveis,
  prévias para os assistentes e originais preservados no backup. Atualize também
  o serviço de backup antes de enviar imagens.

- Consulta, criação e atualização de frentes de trabalho pelo MCP. Atualizações
  exigem a versão lida e preservam o histórico.
- Categorias de falha no relatório de uso, sem guardar mensagens ou conteúdo privado.
- Opção para reconstruir a busca semântica só dos projetos escolhidos.
- Testes automáticos antes da publicação da imagem.

### Corrigido

- Projetos sem mapa próprio de agentes recebem as regras globais na mesma consulta,
  em vez de um erro que exige outra tentativa.
- Um teste antigo esperava que memórias substituídas voltassem à busca comum.
  A conferência agora preserva a regra de mantê-las fora dessa busca.

### Alterado

- Instruções iniciais MCP mais curtas. O guia completo continua disponível na
  ferramenta `usage_guide`, sem mudar argumentos ou validações das ferramentas.

- Frentes aceitam o estado pausado. Use a mesma versão atualizada da OMM em todos
  os processos que acessam esses dados; versões antigas não consolidam suas revisões.
- A documentação de entrada e a organização do repositório explicam melhor por
  onde começar e como desenvolver a aplicação.

