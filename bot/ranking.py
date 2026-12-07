"""Ranking das moedas: quando há mais sinais do que vagas, quem entra primeiro (PESQUISA §39).

Nota maior = prioridade. Sem `strategy.ranking` a ordem é a da lista de moedas (comportamento antigo).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

DIA = 86_400_000


def _barras(df: pd.DataFrame, dias: int) -> int:
    ms = int(df["close_ts"].diff().median()) if len(df) > 2 else DIA
    return max(1, round(dias * DIA / max(ms, 1)))


def nota(df: pd.DataFrame, cfg: dict) -> np.ndarray:
    """Vetor (candle a candle) com a nota da moeda; NaN vira -inf (vai para o fim da fila)."""
    tipo = (cfg.get("strategy") or {}).get("ranking")
    c = df["close"]
    if tipo in ("forca30", "forca90"):                      # momentum: quem mais subiu lidera
        s = c / c.shift(_barras(df, 30 if tipo == "forca30" else 90)) - 1
    elif tipo == "volume":                                   # rompimento com volume forte
        s = df["volume"] / df["vol_ma"]
    elif tipo == "compressao":                               # volatilidade espremida antes do sinal
        v = df["atr"] / c
        s = -(v / v.rolling(_barras(df, 30)).mean())
    elif tipo == "aleatorio":                                # controle do teste
        s = pd.Series(np.random.default_rng(len(df)).random(len(df)), index=df.index)
    else:
        return np.zeros(len(df))
    return s.replace([np.inf, -np.inf], np.nan).fillna(-np.inf).to_numpy(dtype=float)
