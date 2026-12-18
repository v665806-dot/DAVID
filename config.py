"""Конфигурация david-local. Один источник истины для путей и параметров."""
import os
from pathlib import Path

AGENT_NAME = "Давид"

OLLAMA_URL = OLLAMA_URL = "http://127.0.0.1:11434"
MODEL = "david-qwen35:9b"

NUM_CTX = 32768
TEMPERATURE = 0.2
TOP_P = 0.9
NUM_PREDICT = 1024

ROOT = Path(__file__).resolve().parent
KNOWLEDGE_DIR = ROOT / "knowledge"
SKILLS_DIR = ROOT / "skills"
RULES_FILE = ROOT / "david-rules.md"
LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)

MAX_TOOL_FILE_KB = 32
TOOL_PREVIEW_LINES = 120