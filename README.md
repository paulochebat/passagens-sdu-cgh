# Agente de passagens SDU <-> CGH

Coleta preços de passagens (ida na quinta, volta na segunda), alternando a rota a cada semana, e publica um relatório
(`docs/index.html`) para decidir o melhor momento de compra. Tudo roda sozinho no GitHub Actions (segundas e quintas).

## Duas camadas de coleta

1. **Ida e volta combinado**: série contínua para todas as quintas do horizonte (26 semanas), com frequência por antecedência:
   perto (menos de 8 semanas) a cada 3 dias, médio (8 a 16 semanas) semanal, distante (17 semanas ou mais) quinzenal.
2. **Trechos só-ida** (ida na quinta e volta na segunda), nas 8 viagens mais próximas, 1 vez por semana, filtrados pelos
   seus horários. É assim que você compra (dois bilhetes separados).

## Configuração (config.json)

- `start_date`, `horizon_weeks`: primeira ida monitorada e quantas semanas à frente olhar.
- `anchor_thursday` + `anchor_route`: define a rota de cada semana (`a` = SDU->CGH, `b` = CGH->SDU).
- `both_weeks`: monitora também a rota oposta nas N primeiras semanas (0 = desligado; ligar aumenta o consumo de buscas).
- `tiers`, `legs_weeks`, `legs_every_days`: frequência por antecedência e alcance dos trechos só-ida.
- `outbound_windows` / `return_windows`: seus horários (ida: a partir das 17h; volta: antes das 7h ou a partir das 17h).
- `monthly_search_budget`: trava de orçamento (237 = 95% do plano gratuito de 250 buscas da SerpApi).

## Rodar manualmente

```bash
export SERPAPI_KEY="sua_chave"
python collect.py --plan      # mostra o que está devido hoje, sem gastar buscas
python collect.py             # coleta o que está devido hoje
python collect.py --force     # ignora a frequência (respeita o orçamento)
python build_dashboard.py     # gera docs/index.html
```

## Tabelas (passagens.db)

- `searches` / `offers`: ida e volta combinado, com o `price_history` bruto do Google quando vem.
- `legs` / `leg_offers`: trechos só-ida, com a marcação de quais voos estão dentro dos seus horários.
- `v_daily_min`: menor preço por dia de coleta e viagem.
