"""Live fishing probe: attach READ-ONLY to the running client's frame and print every change of the
fishing block plus every system message while you fish BY HAND. Run it once before enabling the
bot's fishing mode, so the packet fields (state / hp / time / mode / goodUse / anim / win) can be
checked against what the game shows -- the DLL decodes the L2J Interlude layout and MythicLand may
differ in a byte or two.

    python tools\\fish_probe.py

What to look for while fishing manually:
  * cast the rod            -> state 1 (ExFishingStart)
  * a fish bites            -> state 2, hp/time filled (StartCombat)
  * press Reeling / Pumping -> each round: mode (1 = the fish pulls -> Reeling right; 0 = resting ->
                               Pumping right), good (1 = your action was right, 2 = wrong), anim
  * the fight ends          -> state 3, win 1 (caught) / 0 (escaped)
  * system messages carry the texts ("You caught ...", "The fish got away", "no bait") with their ids.
Ctrl+C to stop."""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot.shareframe import open_frame


def main() -> int:
    try:
        frame = open_frame(create=False)
    except Exception as e:
        print(f"cannot open the shared frame: {e}\n(is the client running with the proxy, and the bot console started?)")
        return 1
    last = None
    _, since = frame.read_sys(0)                       # skip the backlog, print only new messages
    print("attached; fish by hand now. Ctrl+C to stop.\n")
    t0 = time.time()
    while True:
        f = frame.read_fishing()
        if f is None:
            print("no fishing block in the frame -- the client is running an older ddraw.dll "
                  "(python install_proxy.py, then restart the client)")
            return 2
        if f != last:
            print("%7.1fs  fish  state=%d hp=%d time=%d mode=%d good=%d anim=%d pen=%d color=%d decept=%d lure=%d win=%d type=%d (#%d)"
                  % (time.time() - t0, f["state"], f["hp"], f["time"], f["mode"], f["good"], f["anim"],
                     f["penalty"], f["color"], f["deceptive"], f["lure"], f["win"], f["type"], f["updates"]))
            last = f
        msgs, since = frame.read_sys(since)
        for m in msgs:
            if m["msg"] == 1983:                     # MythicLand's 'L2BT owner=.. skill=..' broadcast: noise
                continue
            args = " ".join("%s:%s" % (a["type"], a["text"] or a["a"]) for a in m["args"])
            print("%7.1fs  sys   msg=%d %s" % (time.time() - t0, m["msg"], args))
        time.sleep(0.1)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
