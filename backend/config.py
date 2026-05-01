from pathlib import Path
import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "agents.yml"


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def agent_registry() -> dict:
    return load_config().get("agents", {})


def tick_minutes() -> int:
    return int(load_config().get("tick_minutes", 20))


def is_free_tier(agent_name: str) -> bool:
    a = agent_registry().get(agent_name)
    if not a:
        return False
    return a.get("tier") == "free"


def agent_exists(agent_name: str) -> bool:
    return agent_name in agent_registry()
