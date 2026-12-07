# Alarme de servidor parado (healthchecks.io, grátis)

Hoje, se o servidor ou o Max travar de madrugada, ninguém fica sabendo até você olhar. Com o healthchecks.io, o Max manda
um "estou vivo" a cada minuto; se parar de chegar, **você recebe um aviso no Telegram/e-mail**.

1. Abra **https://healthchecks.io** → *Sign Up* (grátis; dá para entrar com Google ou GitHub).
2. Na tela do projeto, clique em **Add Check** e configure:
   - **Name:** `Max (Hortolani)`
   - **Period:** `5 minutes` · **Grace:** `10 minutes`
3. Em **Integrations**, ligue o **Telegram** (ele pede para você mandar `/start` para o bot deles) e/ou o e-mail.
4. Copie a **ping URL** do check (algo como `https://hc-ping.com/xxxxxxxx-...`).
   Essa URL não dá acesso a nada além de "marcar sinal de vida", mas mesmo assim não precisa mandar para ninguém.
5. No servidor (`ssh bot@IP` → `nano ~/Hortolani/.env`), preencha a linha:
   ```
   HEALTHCHECK_URL=https://hc-ping.com/xxxxxxxx-...
   ```
6. Salve e rode o `atualizar_servidor.bat`. Em 1–2 minutos o check fica **verde (Up)** no site.

Só o bot principal (Max) manda o sinal: se só os aprendizes estivessem vivos, o alarme não tocaria por engano.
Teste: no servidor, `docker stop hortolani-bot` → em ~15 min chega o aviso → `docker start hortolani-bot`.
