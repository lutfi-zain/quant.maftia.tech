import pandas as pd
import numpy as np
from quant.components.base import BaseComponent
from quant.components.bitview_client import fetch_series
from quant.components.normalization import normalize_metric, compute_cvsc_norm

class VpliCvscComponent(BaseComponent):
    METRIC_NAME = "vpli_cvsc"
    DESCRIPTION = "VPLI / CVSC (Cointime-Adjusted)"
    CATEGORY = "technical"

    def fetch_data(self, full_rebuild: bool = False) -> pd.DataFrame:
        df_price = fetch_series("price")

        if df_price.empty:
            return pd.DataFrame()

        df = df_price.rename(columns={"value": "close"}).copy()
        df = df.sort_values("date").reset_index(drop=True)

        # VPLI: (price - 255-day SMA) / (255-day SMA) * 100
        df["sma_255"] = df["close"].rolling(window=255, min_periods=255).mean()
        df["sma_255"] = df["sma_255"].ffill()
        df["vpli_raw"] = ((df["close"] - df["sma_255"]) / df["sma_255"].replace(0, float("nan"))) * 100.0
        df["vpli_raw"] = df["vpli_raw"].replace([np.inf, -np.inf], float("nan"))

        # Divide by CVSC_norm
        df["cvsc_norm"] = df["date"].apply(lambda d: compute_cvsc_norm(d, db_path=self.db_path))
        df["raw_value"] = df["vpli_raw"] / df["cvsc_norm"]
        df["btc_price"] = df["close"]

        self._incremental_start_date = None
        if not full_rebuild:
            start_date = self.get_latest_date()
            if start_date:
                if not (df["date"] > start_date).any():
                    return df.iloc[0:0]
                self._incremental_start_date = start_date

        return df

    def normalize(self, df: pd.DataFrame) -> pd.DataFrame:
        df["normalized_value"] = df.apply(
            lambda row: normalize_metric(self.db_path, self.METRIC_NAME, row["raw_value"], row["date"]),
            axis=1
        )
        return df

    def store(self, df: pd.DataFrame) -> int:
        return self._default_store(df)

    def rescale(self, df: pd.DataFrame) -> pd.DataFrame:
        from quant.components.normalization import rescale_with_causal_history
        start_date = getattr(self, "_incremental_start_date", None)
        return rescale_with_causal_history(df, start_date=start_date)

    def run_pipeline(self, full_rebuild: bool = False) -> dict:
        return self._default_run_pipeline(full_rebuild=full_rebuild)
