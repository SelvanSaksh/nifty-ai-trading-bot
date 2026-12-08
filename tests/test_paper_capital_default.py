"""The paper capital the bot ships with: ₹40,000 (config default and the
docker-compose fallback agree)."""
from pathlib import Path

from config import Settings


def test_the_default_capital_is_40000():
    assert Settings.model_fields["CAPITAL"].default == 40_000.0


def test_docker_compose_falls_back_to_40000():
    compose = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert "- CAPITAL=${CAPITAL:-40000}" in compose
