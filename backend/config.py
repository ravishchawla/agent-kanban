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


def allowed_spawn_targets(spawner_name: str) -> list[str]:
    """Agents that `spawner_name` is permitted to assign new tasks to.

    Driven by the per-agent `can_spawn_to:` list in agents.yml. An agent
    with no entry (or an empty list) cannot spawn any new work.
    """
    a = agent_registry().get(spawner_name) or {}
    targets = a.get("can_spawn_to") or []
    return [str(t) for t in targets if isinstance(t, str)]


def agent_exists(agent_name: str) -> bool:
    return agent_name in agent_registry()
