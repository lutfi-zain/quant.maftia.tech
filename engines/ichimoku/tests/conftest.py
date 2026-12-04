import os
import sys

ICHIMOKU_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ICHIMOKU_DIR not in sys.path:
    sys.path.insert(0, ICHIMOKU_DIR)
