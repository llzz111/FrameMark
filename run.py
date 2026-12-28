"""一键启动：python run.py [--no-browser]"""
import sys

from src.core.config import DEFAULT_PORT
from src.server import main

if __name__ == "__main__":
    main(open_browser="--no-browser" not in sys.argv)
