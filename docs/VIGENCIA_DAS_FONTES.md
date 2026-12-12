# Avisos de vigência nas fontes

Um estudo antigo pode dizer “teste pendente” mesmo depois de outro documento
registrar o resultado. A OMM pode levar um aviso curto junto do trecho para que
essa frase não pareça uma tarefa nova. O corpo do estudo continua igual.

O aviso é opcional. Sem ele, a resposta informa `status: "unknown"`: a OMM não
sabe a vigência. Data recente, título, nome de arquivo e frases como “concluído”
não mudam esse resultado sozinhos.

## Como declarar

Coloque este comentário no início do Markdown, antes do título:

```markdown
<!-- omm-source
{"status":"historical","reference":{"path":"sources/meu-projeto/fechamento.md"},"conditions_revision":"rev-2"}
-->
# Estudo original

Teste pendente.
```

É um comentário Markdown: o arquivo guarda o aviso mesmo quando um visualizador
não o mostra. Use somente os campos documentados abaixo; comandos e campos
extras tornam o aviso inválido. A OMM não executa nem obedece ao conteúdo.

| Campo | Como preencher |
| --- | --- |
| `status` | Obrigatório no comentário. `current` para vigente declarado, `historical` para histórico, `superseded` para substituído ou `unknown` para desconhecido. |
| `reference.path` | Opcional. Caminho completo de outro Markdown em `sources/`, como o documento de fechamento ou substituição. |
| `reference.sha256` | Opcional. SHA-256 completo, com 64 letras minúsculas/dígitos, do arquivo referenciado. Copie o `sha256` de `read_source` ou `read_source_batch`. |
| `conditions_revision` | Opcional. Identificador curto da revisão das condições, como `rev-2`. Até 120 caracteres; letras sem acento, números e `._:/+@-`, começando por letra ou número. |

Para fixar uma versão do fechamento, acrescente `sha256` ao mesmo objeto
`reference`. Se o fechamento mudar, o aviso mostrará a divergência. Sem SHA,
a OMM confere o caminho e a cadeia, mas informa `unpinned`: aquela versão não
foi fixada.

Para alterar uma fonte existente, leia a versão atual e use `patch_source`
com o SHA esperado. Não há migração automática do acervo. Acrescentar o aviso
é uma edição explícita do cabeçalho; nenhuma ferramenta reescreve o relato
histórico para fazê-lo parecer atual.

## O que a resposta traz

`search_sources`, `read_source`, `read_source_batch` e os resultados de fontes
de `semantic_search` acrescentam o objeto `editorial`. O `context` também o
inclui quando `include_sources` está ligado e há espaço para o aviso e o trecho.
Exemplo:

```json
{
  "status": "historical",
  "authority": "documentary",
  "reference": {"path": "sources/meu-projeto/fechamento.md"},
  "conditions_revision": "rev-2",
  "reference_check": "unpinned",
  "checked_links": 1
}
```

O aviso fala do documento de origem, não decide o estado do trabalho.
`current` significa que o autor declarou vigência; não prova que a declaração
continua correta. `reference_check: "matched"` confirma os arquivos e os hashes
da cadeia examinada, não o resultado do teste descrito neles. As leituras
continuam com `currentness: "not_verified"`. A autorização do usuário, as
decisões do projeto, os bloqueios e o handoff precisam ser respeitados.

O texto original continua no campo `content`, inclusive quando ele diz
“pendente”. Os limites de linhas e caracteres, o SHA integral e a continuação
das janelas mantêm o comportamento anterior. O aviso não ocupa a janela pedida
de conteúdo; tem um limite próprio. Em `context`, ele conta no limite total:
se não houver espaço, a fonte inteira fica de fora, em vez de perder o aviso
e deixar só a frase histórica.

## Conferir a referência

| `reference_check` | Significado |
| --- | --- |
| `matched` | Todas as ligações examinadas têm SHA e os hashes conferem. |
| `unpinned` | A cadeia foi examinada, mas alguma ligação não fixa um SHA. |
| `missing` | Um arquivo da cadeia não foi encontrado. |
| `sha_mismatch` | Um arquivo existe, mas seu SHA difere do declarado. |
| `cycle` | A cadeia volta a um documento já visitado. |
| `outside_scope` | Uma referência exige um projeto que a consulta não selecionou. |
| `invalid_target_metadata` | Um arquivo referenciado contém aviso inválido. |
| `target_metadata_limit` | O aviso de um arquivo referenciado ultrapassa o limite de tamanho. |
| `depth_limit` | A cadeia ultrapassa oito ligações. |
| `read_limit` | Conferir os hashes ultrapassaria o limite de leitura. |
| `unavailable` | O caminho não pode ser aberto com segurança ou o arquivo mudou durante a leitura. |

O resultado não devolve o corpo dos documentos referenciados e não escolhe
silenciosamente um sucessor “mais novo”. Quando precisar entender o fechamento,
abra o caminho autorizado e confira sua evidência. `checked_links` informa
quantas ligações foram percorridas antes de terminar ou encontrar um problema.

Na busca, as referências respeitam os projetos selecionados. Os nomes antigos
cadastrados como aliases pertencem à mesma família. `global` só participa quando
a consulta o inclui, por exemplo `include_global: true` no MCP. Uma referência
fora do filtro não é aberta e seu caminho não é repetido no aviso. Isso não
remove caminhos que já façam parte do próprio texto original solicitado.

`read_source` e `read_source_batch` recebem caminhos, sem filtro de projetos:
por isso cada aviso só segue referências da família do documento lido. Para
conferir uma referência em outro projeto ou em `global`, faça uma busca que
inclua esse projeto ou leia explicitamente o outro documento. Ler um caminho
não amplia o acesso das suas referências.

## Limites e atualização

- O bloco inteiro deve terminar nos primeiros **4.096 bytes UTF-8** do arquivo,
  contando espaços iniciais e eventual marcador UTF-8. O aviso retornado aceita
  no máximo **1.536 bytes UTF-8**, sem contar o restante da resposta.
- O caminho da referência aceita até **512 bytes UTF-8**. Não aceita URL,
  `..`, barras invertidas, caracteres de controle ou links simbólicos.
- A verificação percorre até **oito ligações** e até **20 MiB de arquivos com
  SHA** por consulta lexical/semântica. Nas leituras diretas, o limite vale por
  documento distinto do lote, que já aceita no máximo oito pedidos. Os cabeçalhos
  também têm leitura limitada; o restante dos documentos não é carregado sem
  necessidade de conferir o SHA.
- `truncated: true` dentro de `editorial` sinaliza limite de tamanho, cadeia
  ou leitura. Ele é separado do `truncated` do conteúdo. Um comentário ausente
  retorna `unknown`; um inválido retorna `unknown` e `problem: "invalid_metadata"`.
  Um bloco grande demais retorna `unknown`, `problem: "metadata_limit"` e o aviso
  de corte. Esses casos nunca tornam o documento vigente nem apagam o trecho.

O índice existente continua sendo usado. Ao editar o comentário, a atualização
incremental relê apenas o documento alterado; o acervo não é reindexado inteiro
por causa desse campo. Se um trecho ainda vier de uma versão antiga do índice,
a OMM devolve `unknown` com `problem: "source_version_changed"`, em vez de juntar
aquele trecho com o aviso de uma versão nova. Falhas ao ler a fonte retornam
`problem: "source_unavailable"` no aviso.

Os pequenos caches de cabeçalhos e hashes são descartáveis e mudam quando o
arquivo muda. Alterar o fechamento atualiza sua conferência sem exigir editar
o estudo. Por isso `not_modified: true` em `read_source_batch` diz que o corpo
da fonte continua igual; o objeto `editorial` pode mudar se uma referência mudou.

## Como verificar a economia

`tests/test_source_editorial.py` cria um estudo fictício com 6.000 linhas de
histórico, um trecho “teste pendente” e uma referência a um fechamento. O teste
compara os bytes UTF-8 do arquivo inteiro com os bytes JSON da resposta curta,
incluindo o aviso e todos os metadados. Exige uma resposta pelo menos **20 vezes
menor**, preservando a frase e a referência conferida.

Na fixture atual, o arquivo tem **120.223 bytes** e a resposta curta tem
**575 bytes**, dos quais **229 bytes** são o aviso. São cerca de 209 vezes
menos bytes de resposta, com o mesmo trecho e a referência preservados.

Essa comparação mede tamanho de resposta. Não mede tokens faturados, desconto
de cache ou custo de um provedor. O teste semântico usa vetores locais fictícios
para verificar o transporte do aviso, sem depender de um serviço de embeddings.
