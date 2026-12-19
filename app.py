from demo.fuwRSI_Backtest import fuwRSI_Backtest, Params
from pythongo.backtesting.engine import run
from pythongo.backtesting.models import Config

if __name__ == "__main__":
    params = Params(
        exchange="SHFE",
        instrument_id="fu2701",
    )

    backtesting_config = Config(
        access_key="AHBcoHjE2mX4AX4DJP7NfP",
        access_secret="oWEDJWtyzfz1yqlMyVykZTm4zlGvWSi+zg2jLUL+O+E=",
        fee_rate=0.000036,
        save_order_details=True
    )

    run(
        config=backtesting_config,
        strategy_cls=fuwRSI_Backtest(),
        strategy_params=params,
        start_date="2026-12-01",
        end_date="2026-12-04",
        initial_capital=1000000
    )