"""instances.py: a character keeps its instance name + console port; a new one gets the next free."""
import tempfile
from pathlib import Path

from l2bot import instances


def test_known_new_and_busy_port():
    f = Path(tempfile.mkdtemp()) / "instances.json"
    instances.save({"heal": {"name": "", "port": 8777}, "dwarf": {"name": "second", "port": 8778}}, f)
    free = lambda p: True
    assert instances.resolve("Heal", f, free) == ("", 8777)            # case-insensitive, remembered
    assert instances.resolve("dwarf", f, free) == ("second", 8778)
    # a new character: its own name, the first port nobody owns -- and it is remembered
    assert instances.resolve("Alice", f, free) == ("alice", 8779)
    assert instances.load(f)["alice"] == {"name": "alice", "port": 8779}
    # its remembered port is busy today: same settings, the next free port (not saved)
    assert instances.resolve("dwarf", f, lambda p: p != 8778) == ("second", 8780)
    assert instances.load(f)["dwarf"]["port"] == 8778


def test_first_character_gets_the_default_instance():
    f = Path(tempfile.mkdtemp()) / "instances.json"
    assert instances.resolve("bob", f, lambda p: True) == ("", 8777)   # farm.yaml, logs/bot.log
    assert instances.resolve("dwarf", f, lambda p: True) == ("dwarf", 8778)
