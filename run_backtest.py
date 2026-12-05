
import runpy
import sys
from pathlib import Path


def main():
    print("=" * 50)
    print("PRIVATE MARKET SIGNALS")
    print("HISTORICAL BACKTEST")
    print("=" * 50)

    backtest_file = Path(__file__).resolve().parent / "backtest.py"

    if not backtest_file.exists():
        print("ERROR: backtest.py was not found.")
        sys.exit(1)

    try:
        print("\nStarting backtest...\n")

        runpy.run_path(
            str(backtest_file),
            run_name="__main__"
        )

        print("\nBacktest execution finished.")

    except Exception as error:
        print(f"\nBACKTEST ERROR: {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
