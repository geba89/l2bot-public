"""Shelved code, kept for reference -- NOT used by the running bot.

Two abandoned routes live here (see CLAUDE.md for why each was dropped):

  * The PACKET-PROXY route -- proxy.py, crypt.py, opcodes.py, packets.py, buffer.py, world.py,
    brain.py, discover.py, recorder.py, gui.py, runtime.py. Blocked because WinDivert's driver is
    refused by this machine's enforced WDAC allow-list policies, and the server's custom login
    Blowfish key was never recovered.
  * The MEMORY + INPUT route -- wininput.py (SendInput scan-code injection).

The bot that actually runs is the shared-frame stack: l2bot/shareframe.py, farmbrain.py, summon.py,
webserver.py, config_io.py, procutil.py, geodata.py, names.py. Nothing in there imports anything
here; these modules only import each other (relative imports), so they were moved as one package.

`run.py` and tests/test_flow.py, tests/test_gui.py drive this legacy stack and import from `legacy.*`.
"""
