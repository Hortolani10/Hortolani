# Plano para o dinheiro real (Max)

Escrito em 07/12/2026. Base: PESQUISA.md §37–40. **A decisão de ligar dinheiro real é sempre do Vitor**; este plano só
transforma "quando o mercado virar" em critérios objetivos. Nada aqui liga nada sozinho.

## 1. O que já está provado (simulação com dados reais da Binance, desde 2017/2018)

| Teste | Resultado | Veredito |
|---|---|---|
| Sensibilidade (trava × stop móvel) | regra atual no meio de um platô: vizinhos +48% a +66% | ✅ robusta |
| Walk-forward (2021–26, fora da amostra) | regra fixa +58,5%; re-otimizar todo ano +26% | ✅ manter fixa |
| Bootstrap das operações | positivo em 99% dos 5.000 caminhos | ✅ |
| 26 moedas × 16 | melhor nos 5 períodos, mesma queda | ✅ |
| Ranking das moedas / trava por ATR / freio de pânico | sem ganho consistente | ❌ não usados |

## 2. O que esperar (carteira completa: 60% bot + 40% cofre BTC/ETH)

| Medida | Valor |
|---|---|
| Queda máxima no histórico (2018–2026) | 22% |
| **Queda máxima realista (bootstrap, 95% dos casos)** | **34%** |
| Queda máxima em casos raros (99%) | 40% |
| Pior janela de 12 meses no histórico | −22% |
| Chance de um ano qualquer fechar no prejuízo | ~10% (5% dos anos: −7% ou pior) |
| Ano típico (mediana do bootstrap) | +28% |

O motor de retorno é o **cofre** (segue a tendência do BTC/ETH): o bot sozinho fez +51% desde 2018 com queda de 10%; a
carteira com 40% de cofre fez +823% com queda de 22%. O cofre é também o que mais oscila. Retorno passado não garante o
futuro: boa parte veio das altas de 2019–2021 e 2023–24.

**Fração do cofre = botão de risco** (é escolha de perfil, não há número "certo"):

| Cofre | 2018–2026 | Queda máx. | Pior ano |
|---|---|---|---|
| 0% (só bot) | +51% | 10% | −2% |
| 20% | +289% | 13% | −8% |
| 30% | +505% | 18% | −12% |
| **40% (atual)** | +823% | 22% | −15% |
| 50% | +1290% | 26% | −18% |

## 3. Critérios para ligar (todos precisam estar ✅)

Os critérios 1 e 2 aparecem todo dia na auditoria da Nina (seção "Caminho para o dinheiro real").

1. **Mercado:** BTC em ALTA no diário há pelo menos 14 dias seguidos (o Max e o cofre só operam nessa condição; ligar
   antes é só pagar para esperar).
2. **Bot ao vivo coerente com a simulação:** pelo menos 20 operações do Max em paper desde 06/12/2026 e nenhuma 🔴 na
   auditoria da Nina nos últimos 30 dias (stops executando, trava ativando, sem gap anormal).
3. **Testnet:** 2 semanas na testnet da Binance com ordens de verdade (stop na corretora, reconciliação após reinício,
   alerta no Telegram) sem erro.
4. **Segurança:** chave da API **sem permissão de saque**, restrita ao IP do servidor, só no `.env`; login do servidor só
   por chave SSH (já feito).
5. **Valor:** um montante que, se cair **40%**, não muda nada na sua vida nem te faz desligar o bot no pior momento.

## 4. Como começar e crescer

- **Fase 1 (3 meses):** valor pequeno (sugestão: 100–200 USDT). Objetivo é conferir a execução real, não ganhar.
- **Fase 2:** só aumenta se, na fase 1, a queda ficou abaixo de 34%, não houve 🔴 e o resultado ficou dentro da faixa do
  bootstrap. Aumentos em degraus (ex.: dobrar), nunca depois de uma perda para "recuperar".

## 5. Regras de parada (combinadas antes, para não decidir no susto)

| Situação | Ação |
|---|---|
| Carteira 25% abaixo do pico | normal dentro do esperado: não mexer, só observar |
| Carteira **34%** abaixo do pico | pausa compras novas e revisão completa com o Claude |
| Carteira **40%** abaixo do pico | desliga o dinheiro real e volta para paper |
| 🔴 na auditoria da Nina com dinheiro real | pausa até corrigir |
| 3 meses seguidos abaixo do pior 5% esperado | revisão: algo mudou no mercado |

## 6. O que nunca fazer

- Alavancagem, futuros ou short com dinheiro real.
- Mexer manualmente nas posições do bot ou desligar o stop.
- Aumentar o valor depois de perda, ou mudar regra por causa de uma semana ruim.
- Colocar chave/senha no chat ou em qualquer arquivo fora do `.env`.
