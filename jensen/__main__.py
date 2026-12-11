"""Start the app: python -m jensen"""
import uvicorn

from . import agents
from . import config as cfg
from .app import create_app

if __name__ == "__main__":
    uvicorn.run(create_app(cfg.DB_PATH, agents.make_llm()), host="127.0.0.1", port=8000)
