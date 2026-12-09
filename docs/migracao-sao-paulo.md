# Migração do SIGASE para São Paulo (Supabase + Vercel)

> **Concluída em 09/12/2026.** Produção: https://sigase.vercel.app (Vercel `gru1`, branch `main`) com o banco
> **Sigase-Db-BR** (Supabase `sa-east-1`). O Render foi suspenso e o banco antigo **SIGASE-db** (Canadá) pausado,
> sem gravações depois da cópia. Medido após a troca: consulta ao banco ~350 ms (antes ~930 ms), página ~130 ms
> (antes ~490 ms), sem a espera de 20 s+ do primeiro acesso.
>
> Pendente: apagar o SIGASE-db depois de 1 a 2 semanas sem problemas e remover `SUPABASE_DATABASE_ANTIGO_URL` do `.env`.

**Objetivo:** servidor e banco na mesma região (São Paulo), perto da seção.

| | Hoje | Depois |
|---|---|---|
| Servidor | Render, Oregon (EUA) | Vercel, São Paulo (`gru1`) |
| Banco | Supabase, Canadá (`ca-central-1`) | Supabase, São Paulo (`sa-east-1`) |
| Primeiro acesso após um tempo parado | mais de 60 s | ~1 s no pior caso |
| Cada clique (medido em 08/12/2026) | 0,9 a 1,9 s | estimado 0,1 a 0,3 s |

O código continua em **Python**: a Vercel roda o `server.py` como função. Não há reescrita em Node.js.

---

## Etapa 0 — Preparativos (você)

- [ ] Criar conta na **Vercel** (entrar com o GitHub do repositório).
- [ ] Criar um **projeto novo no Supabase** na região **South America (São Paulo)**, com senha forte para o banco. O projeto atual continua como está.
- [ ] Escolher o endereço novo: `sigase.vercel.app` (se estiver livre) ou um domínio próprio.
- [ ] Combinar uma **janela de manutenção** de ~30 min fora do expediente para a troca (Etapa 3).

> Plano gratuito da Vercel (Hobby): permitido para uso não comercial. Para garantia, o Pro custa US$ 20/mês.
> Supabase gratuito: pausa o projeto depois de 7 dias **sem nenhum acesso**; com uso diário, não pausa.

## Etapa 1 — Preparar o código (eu, numa branch `vercel`, sem mexer no que está no ar)

1. **Detectar a Vercel** além do Render (`VERCEL=1`), para manter o cookie seguro (`Secure`), o HSTS e o IP real do usuário no bloqueio de tentativas de login.
2. **Ponto de entrada da função:** `api/index.py` reaproveita o `SigaseHandler` do `server.py`.
3. **`vercel.json`:** região `gru1`, build da tela (`web/`), rotas `/api/*` para a função, redirecionamentos `/novo` → `/` e `/classico` → `/classico/`, e cabeçalhos de segurança.
4. **Arquivos públicos:** o build monta uma pasta só com o que pode ser público: a tela nova, a versão clássica e `assets/`. O `.env` e o `server.py` nunca são servidos.
5. **Estado que hoje fica na memória do servidor passa para o banco** (na Vercel o servidor não fica ligado o tempo todo):
   - quem está editando cada documento e quem salvou por último;
   - bloqueio de tentativas de login.

   São duas tabelas pequenas. **Mostro o SQL antes de aplicar.**
6. **Banco:** o `migrate.py` aplica o schema no momento da publicação, não na inicialização. A conexão usa o modo de conexões compartilhadas do Supabase (porta **6543**), com uma única conexão por pedido.
7. **Testes:** todos os atuais (segurança, rotas, férias, conflito, importações) mais os novos de presença e bloqueio no banco.

## Etapa 2 — Ensaio (sem afetar ninguém)

1. **Cópia de ensaio dos dados** do Supabase atual para o novo, com um script (`scripts/copiar_banco.py`). As senhas dos bancos vão em variáveis de ambiente, nunca no código. A cópia:
   - cria as tabelas com o `schema.sql` e as migrações;
   - copia os dados tabela por tabela, na ordem das dependências;
   - ajusta os contadores de id (sequências);
   - só depois cria os gatilhos de auditoria, para a cópia não gerar registros falsos no Histórico;
   - não copia as sessões de login (com o endereço novo, todos entram de novo);
   - **confere a quantidade de linhas de cada tabela** nos dois bancos.
2. **Publicação de prévia na Vercel** apontando para o banco novo.
3. **Você e a seção testam** com a lista abaixo e medimos o tempo de cada clique.

### Lista de conferência
- [ ] Login, troca de senha e saída
- [ ] Página inicial, tarefas, caixa de entrada e avisos
- [ ] Dados da Unidade: ver, editar, importar planilha
- [ ] Escalas de serviço
- [ ] Aditamento, pernoite e FATD: criar, editar, imprimir (moldura, sem cortes)
- [ ] Dois usuários no mesmo documento: aviso de quem está editando e conflito ao salvar
- [ ] Requerimentos (prorrogação e adiantamento do 13º)
- [ ] Mapas da força
- [ ] Plano de férias: lançar, importar planilha, avisos de início e apresentação
- [ ] Usuários e Histórico (as alterações aparecem com o nome de quem fez)
- [ ] Versão clássica em `/classico/`

## Etapa 3 — Troca (janela de ~30 min)

1. Avisar a seção e **pausar o Render**, para ninguém gravar no banco antigo durante a cópia.
2. **Cópia final** dos dados e conferência das quantidades.
3. **Publicar a versão de produção** na Vercel e repetir rapidamente a lista de conferência.
4. **Enviar o endereço novo** para a seção. Opcional: o Render volta só para redirecionar quem abrir o endereço antigo.

## Etapa 4 — Depois da troca

- Acompanhar por 1 a 2 semanas.
- Manter o Supabase antigo **pausado** como cópia de segurança. Depois, desligar o Render (e cancelar o plano, se for pago) e apagar o projeto antigo.

### Como voltar atrás
Até a Etapa 4, o Render e o banco antigo ficam intactos: basta reativar o Render. O que for gravado no banco novo depois da troca fica só lá; nesse caso eu copio de volta o que for preciso.

---

**Quem faz o quê:** as contas, os projetos e as senhas (Etapa 0) e as aprovações ficam com você. O código, o script de cópia, os testes e o roteiro da troca ficam comigo. Nenhuma mudança no banco de produção é feita sem a sua aprovação.
