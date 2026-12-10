# Cuidar dos arquivos pela OMM

O assistente pode medir, examinar e organizar os arquivos guardados na OMM pela
própria conexão. Você acompanha a operação na conversa. Não precisa copiar um
programa Python para o servidor para cada limpeza.

Essas ferramentas precisam existir na versão instalada da OMM. Se não aparecerem,
atualize a aplicação e reconecte o assistente. [Veja como atualizar](USAR_MCP.md#dados-e-atualizações).
Atualizar o código e organizar seus dados são operações diferentes.

## O que pedir ao assistente

> Confira o espaço usado pelo projeto meu-projeto. Examine os pacotes antigos,
> preserve as fontes e os resultados que ainda têm utilidade e consolide as
> conclusões em um documento técnico. Mostre o que será preservado e retirado.

O assistente primeiro consulta o estado do projeto e o conteúdo dos arquivos.
Ele escreve ou confere o documento técnico antes de preparar a retirada.
Quando a limpeza estiver autorizada, aplica o plano pela OMM e acompanha o resultado.

Um arquivo de programa não vira uma explicação apenas por ser comprimido ou
receber um nome terminado em `.md`. O assistente precisa entender e registrar
o conhecimento útil. Os originais que ainda são necessários continuam preservados.

## Ferramentas disponíveis

| Para fazer isto | O assistente usa |
| --- | --- |
| Ver o tamanho dos dados por área ou projeto | `storage_report` |
| Listar arquivos guardados para recuperação | `list_artifacts` |
| Examinar todos os membros de um pacote TAR, TAR.GZ, TAR.XZ ou ZIP | `inspect_artifact_archive` |
| Abrir um trecho de um membro já examinado | `read_archive_member` |
| Comparar os hashes esperados de até 200 membros de uma vez | `verify_archive_members` |
| Conferir um plano sem retirar os originais | `prepare_artifact_curation` |
| Aplicar o mesmo plano conferido | `apply_artifact_curation` |
| Consultar andamento, resultado ou inventário do pacote | `get_maintenance_job` |
| Encontrar operações anteriores do projeto | `list_maintenance_jobs` |
| Pedir uma pausa antes do próximo lote | `pause_maintenance_job` |
| Retomar depois de uma pausa ou interrupção | `resume_maintenance_job` |

As chamadas demoradas devolvem um identificador de operação, chamado `job_id`.
O trabalho continua no servidor. Fechar a conversa não apaga seu registro.
Se o serviço reiniciar, o assistente consulta o registro e pede a retomada.

## Como interpretar o resultado

- **Em conferência:** a OMM está verificando o plano e os arquivos.
- **Pronto:** a conferência terminou. Nada foi retirado por essa preparação.
- **Em aplicação:** a OMM preserva o conteúdo necessário e conclui cada lote.
- **Pausado:** o lote em andamento terminou; o próximo ainda não começou.
- **Interrompido ou com erro:** o assistente lê a causa e os recibos antes de retomar.
- **Concluído:** todos os lotes do plano terminaram, incluindo a atualização da busca.

Uma referência nova, um arquivo diferente ou um membro desconhecido pode bloquear
a retirada. A operação mantém os registros necessários para conferir o problema.
Não apague esses registros para tentar forçar a continuação.

Pedir pausa não desfaz lotes concluídos. Uma inspeção ou leitura de membro é uma
operação única; o pedido de pausa não interrompe a leitura no meio do pacote.
Durante uma transação de curadoria, leituras e gravações comuns podem aguardar;
a consulta de andamento continua disponível.

O relatório separa tamanho lógico de blocos alocados observados. O saldo lógico
desconta o novo conteúdo preservado. Isso não mede quanto espaço livre apareceu
no disco, nem remove versões antigas do histórico Git.

## Limites atuais

O inventário mostra os arquivos existentes. Uma listagem rápida não verifica
todos os bytes; a inspeção completa faz essa verificação. Outros formatos podem
continuar guardados e ser recuperados por `read_artifact`, sem interpretação
automática. Pacotes TAR esparsos e fluxos comprimidos concatenados são recusados.

O ZIP aceita pacotes de até 2 GiB com métodos Stored ou Deflate. A expansão
total é limitada a 16 GiB e cada membro pode expandir até mil vezes o tamanho
comprimido. A inspeção confere o CRC e o SHA-256 de cada arquivo. ZIP64, criptografia, volumes
separados, links, caminhos inválidos e nomes repetidos são recusados. Para
curadoria que reconstrói um pacote, veja os formatos do motor no contrato
técnico. A comparação em lote usa o inventário da inspeção. Uma nova leitura
do pacote é necessária se você precisa verificar novamente os bytes.

Use `list_artifacts` para localizar arquivos por SHA do conteúdo ou tamanho.
Identifique as partes e sua ordem pelo manifesto do pacote. A OMM confere
essa ordem, o tamanho total e o SHA do pacote na inspeção. Preserve os
originais se o vínculo entre as partes depender só de nomes parecidos.

O plano enviado contém somente dados. Ele não permite executar comandos ou
programas enviados pelo assistente. O acesso usa a autenticação já configurada;
chamar um papel de “administrador” não cria uma permissão separada no servidor.

O backup preserva planos e resultados concluídos. Uma transação ainda pendente
deve ser retomada antes de sincronizar. Conflitos entre registros de manutenção
não são resolvidos escolhendo silenciosamente o mais recente.

Quem integra outro cliente encontra os campos e limites no
[contrato técnico de manutenção](technical/MANUTENCAO_DE_ARTEFATOS.md).
