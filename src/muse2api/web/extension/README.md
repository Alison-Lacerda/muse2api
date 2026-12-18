# Importador de Cookies muse2api (Extensão do Chrome)

Extensão do Chrome (Manifest V3) que lê os cookies de login do `muse.ai` (incluindo os `httpOnly`) do seu navegador e os envia para o seu gateway `muse2api` com um clique.

## Por que isso é necessário

Os cookies principais do `muse.ai` (`hatch_sess`, `hatch_native_auth_device`, além de `hatch_gw` e `hatch_vml` quando o `muse.ai` os define) são todos `httpOnly`, ou seja, o JavaScript comum de uma página web não consegue lê-los. Somente uma extensão do navegador com permissão de `cookies` tem acesso a eles.

## Instalação (modo desenvolvedor)

1. Baixe o arquivo `muse2api-cookie-extension.zip` no painel do `muse2api` (aba **Contas** > botão **Baixar extensão**) e extraia a pasta.
2. Abra `chrome://extensions` no Chrome.
3. Ative o **Modo do desenvolvedor** (chave no canto superior direito).
4. Clique em **Carregar sem compactação** e selecione a pasta extraída.
5. O ícone da extensão aparecerá na barra de ferramentas.

## Como usar

1. Entre em [https://muse.ai/](https://muse.ai/) neste navegador até visualizar a interface do chat.
2. Clique no ícone da extensão na barra de ferramentas.
3. Preencha:
   - **URL do Gateway**: o endereço base da sua instância `muse2api`, por exemplo `https://seu-servidor:18610`. Você pode copiar da barra de endereços quando o painel estiver aberto.
   - **Chave de administração**: o token Bearer usado em `/admin/*` (`MUSE2API_ADMIN_KEY`, ou a chave gerada `m2a-...` em `data/api_key` quando não houver chave admin separada).
   - **Rótulo da conta** (opcional): um nome para identificar a conta.
4. Clique em **Ler e importar**.

A extensão lê os cookies do `muse.ai` no navegador e envia para `POST {gateway}/admin/accounts`. A resposta exibe o ID da conta e a data de expiração.

## Permissões

- `cookies`: ler os cookies do `muse.ai` e observar atualizações de sessão.
- `storage`: salvar localmente a URL do Gateway, a chave de administração e as configurações de sincronização (nunca os cookies).
- `alarms`: agendar sincronizações periódicas em segundo plano quando a sincronização automática estiver ligada.
- `https://muse.ai/*`, `https://*.muse.ai/*`: ler cookies desse domínio.
- Opcional: a URL do seu Gateway (solicitada ao ativar ou importar, somente para a origem configurada).

## Sincronização automática e múltiplas contas

Ative **Sincronizar automaticamente** no popup a partir de uma janela normal (não anônima) para enviar cookies atualizados do `muse.ai` automaticamente quando houver alteração ou no intervalo escolhido (padrão de 6h). Reimportar com o mesmo rótulo atualiza a conta existente (`upsert: true`); importar com um novo rótulo cria uma conta separada no pool.

## Validade dos cookies

O `muse.ai` encerra o login 30 dias após a entrada, e nada no gateway prolonga esse prazo: o endpoint de sessão renova apenas `hatch_vml` (48h, renovado a cada keepalive), e as cópias de `hatch_sess` emitidas depois não estendem o prazo real no servidor. Por isso, a página de Contas exibe a expiração real de `hatch_sess` / `hatch_native_auth_device` (a que vencer primeiro). Faça login novamente e reimporte (um clique) antes do vencimento.

## Idiomas

O popup está disponível em Português (BR) como padrão, além de English, Tiếng Việt e 中文 no seletor do topo.
