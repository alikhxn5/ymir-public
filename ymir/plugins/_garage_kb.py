"""_garage_kb.py — a small, CURATED reference knowledge base (ported
verbatim from jarvis.garage_kb) for the specific
project car the garage handler supports: a Nissan S14 chassis with a GM LS
engine swap, a Nissan 300ZX (Z32) manual transmission, and a Holley
Terminator X standalone ECU.

Why this exists
---------------
The garage handler answers two kinds of question:

  1. Stable, well-known facts about *this* build (24x vs 58x reluctor,
     ECU/main-relay/injector wiring basics, common Terminator X DTCs, the
     LS->Z32 adapter / flywheel / clutch / starter combination, base-timing
     and TPS-autoset steps, and torque/fluid specs). These don't change and
     shouldn't cost an API call or depend on the web being reachable.

  2. Open-ended questions, which still go to the guarded web-grounded agent.

This module serves case (1) two ways:

  * lookup(text) -> str | None
        Returns a concise plain-text answer for a recognised topic, or None.
        The handler can reply instantly with NO AI spend.

  * grounding_for(text) -> str
        Returns the relevant curated snippet(s) (possibly empty) so the handler
        can PREPEND them to the agent prompt — grounding the model in correct,
        build-specific numbers before it reaches for the web.

Everything here is plain text (iMessage-friendly) and pure-stdlib. The numbers
are widely-published baselines for this platform; they are starting points, not
a substitute for the Holley manual / a factory service manual. Where a value
depends on the exact LS variant or gearbox year, the entry says so.

This file has no side effects and never raises.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Each entry: (topic_key, [keywords...], plain-text body).
# Keywords are matched case-insensitively as substrings against the user's
# message. Order matters only for which single entry lookup() returns first;
# grounding_for() returns ALL matches.
# --------------------------------------------------------------------------- #

_RELUCTOR = (
    "reluctor",
    ["reluctor", "24x", "58x", "crank trigger", "crank sensor", "cam sync",
     "trigger wheel", "tooth", "tach", "no spark", "won't start", "wont start",
     "cranks no start", "crank no start"],
    "Terminator X — LS reluctor / trigger (24x vs 58x):\n"
    "- Gen III LS (most 1999-2007 truck & early car engines, LS1/LS6, 4.8/5.3/"
    "6.0) use a 24x crank reluctor wheel + 1x cam sensor.\n"
    "- Gen IV LS (most 2008+, L92/LS3/L76 and 2006+ truck) use a 58x crank "
    "reluctor + 4x cam (4x on the cam sprocket).\n"
    "- This MUST match the engine. In the Terminator X software set the "
    "'Ignition Type' / crank+cam configuration to 24x or 58x to match your "
    "long-block. Wrong setting = no/erratic spark, won't start, or a wandering "
    "tach.\n"
    "- Terminator X (PN 550-9xx) ships configured but ALWAYS confirm the 24x/"
    "58x selection against your actual engine before first crank.\n"
    "- If you swapped a Gen III cam/timing set into a Gen IV block (or vice "
    "versa) the reluctor follows the CRANK reluctor wheel and the CAM sensor "
    "trigger, not the block casting — verify both.",
)

_WIRING = (
    "wiring",
    ["wiring", "main relay", "relay", "ground", "grounds", "power",
     "ignition switch", "switched power", "injector wiring", "injectors",
     "fuse", "harness", "12v", "battery feed", "pinout", "ecu power"],
    "Terminator X wiring basics (LS swap):\n"
    "- Main power: the harness has a fused battery+ (RED) and switched "
    "ign (PINK/white) feed. Run the RED to a clean battery+ stud (fused ~20A), "
    "the IGN wire to a switched-12V source that is HOT in RUN and CRANK (not "
    "just ACC).\n"
    "- The Terminator X drives its own internal main relay; you generally do "
    "NOT add an external ECU relay unless powering extra loads. Feed the fuel "
    "pump from the ECU's relay output / dedicated pump relay so the pump only "
    "runs with the engine (prime-then-off behavior).\n"
    "- Grounds are critical: bolt the harness power grounds (BLACK) AND a "
    "battery-to-block AND block-to-chassis strap to clean, bare metal. Most "
    "'random sensor noise / won't tune' problems are bad grounds.\n"
    "- Injectors: LS coils and injectors are separate. The Terminator X main "
    "harness lands the 8 injector connectors (USCAR/EV6) and the 8 coil "
    "connectors; confirm you have the matching coil sub-harness for your coil "
    "type (square LS truck coils vs LS1/round). Injector firing is sequential "
    "on Terminator X.\n"
    "- Sensors that must be connected for a no-fault start: crank, cam, MAP "
    "(internal on Terminator X), TPS, ECT (coolant), IAT, wideband O2 "
    "(included), and TCS/throttle for drive-by-wire if equipped.",
)

_DTC = (
    "dtc",
    ["dtc", "dtcs", "trouble code", "fault code", "check engine", "cel",
     "error code", "code 1", "code 2", "fault", "limp"],
    "Common Terminator X DTCs / faults and what they usually mean:\n"
    "- MAP sensor fault: internal MAP unhappy — check the vacuum reference is "
    "actually connected to manifold vacuum, no leaks.\n"
    "- TPS fault / 'TPS autoset needed': throttle position out of range — "
    "(re)run the TPS Autoset (idle closed, then WOT) in the handheld.\n"
    "- ECT / IAT (coolant/air temp) fault: open or shorted sensor — check the "
    "connector and that you're using LS-style temp sensors the kit expects.\n"
    "- Cam/Crank sync error or 'sync loss': almost always the 24x/58x setting "
    "doesn't match the engine, a miswired cam/crank connector, or a bad "
    "reluctor gap. Recheck the trigger config first.\n"
    "- O2 / wideband heater fault: wideband not warmed up or sensor aging — let "
    "it heat; replace the LSU sensor if it persists.\n"
    "- Low/again battery voltage fault: charging/ground problem; verify grounds "
    "and alternator output.\n"
    "Pull codes on the handheld (3.5\" or LCD) under the diagnostics/fault "
    "menu; clear after fixing and re-test.",
)

_DRIVELINE = (
    "driveline",
    ["adapter", "adapter plate", "bellhousing", "flywheel", "clutch",
     "starter", "pilot bearing", "input shaft", "z32 trans", "z32 transmission",
     "300zx trans", "300zx transmission", "gearbox", "transmission mate",
     "mate", "spigot", "throwout", "release bearing"],
    "LS -> Z32 (300ZX) manual trans driveline:\n"
    "- Adapter: you need an LS-to-Nissan adapter plate (e.g. CD009-style and "
    "Z32 vendors such as McLeod/Collins/Sikky-type kits). The Z32 box is the "
    "same Nissan family as the CD/Z33 boxes for adapter purposes — confirm the "
    "kit explicitly lists Z32.\n"
    "- Flywheel: use the LS flywheel that matches BOTH your crank reluctor era "
    "AND the adapter kit's required clutch. LS flywheels differ Gen III vs Gen "
    "IV by reluctor (24x vs 58x) AND by crank flange bolt pattern/offset "
    "(early vs late, e.g. LS1 vs LS3 spacing) — order the flywheel the adapter "
    "kit specifies.\n"
    "- Clutch: the kit dictates the clutch disc spline (it must match the Z32 "
    "input shaft) and the friction disc that fits the flywheel step. Don't mix "
    "a random LS clutch with the Z32 input shaft.\n"
    "- Pilot/spigot bearing: a Nissan-to-LS pilot bearing/bushing adapts the "
    "LS crank pocket to the Z32 input-shaft nose. It's usually in the kit; "
    "verify the input-shaft pilot diameter.\n"
    "- Starter: use an LS starter, but clocking/teeth must clear the adapter — "
    "many kits call for a specific LS starter (e.g. a mini/late-truck starter). "
    "Confirm the ring-gear tooth count matches the flywheel (LS is 168-tooth on "
    "most setups) and the starter the kit lists.\n"
    "- Throwout/release bearing: Z32 uses a hydraulic concentric or fork "
    "depending on year — match the slave/throwout the kit provides to your "
    "Z32 box (early vs late 300ZX differ).",
)

_TUNING = (
    "tuning",
    ["base timing", "timing", "tps autoset", "tps", "iac autoset", "iac",
     "autoset", "base map", "initial startup", "first start", "set timing",
     "lock timing", "timing light", "afr target", "idle setup", "tune"],
    "Base timing + TPS/IAC autoset (Terminator X first-start):\n"
    "1) Build the base map with the handheld wizard: enter engine cubic inches, "
    "cam size, injector size (lb/hr), idle RPM target, and rev limit. This "
    "writes a startable map.\n"
    "2) TPS Autoset: key on/engine off, follow the handheld — it captures "
    "closed-throttle and wide-open (WOT) voltages. Do this before first start "
    "and any time you adjust the throttle stop/blade.\n"
    "3) IAC autoset: let it learn idle air after the engine is warm; the "
    "handheld has an idle/IAC setup routine. Set the throttle plate so the IAC "
    "has authority (small cracked-open base air).\n"
    "4) Set/verify BASE TIMING: in the software, enable 'Lock Timing' (locks "
    "spark to a fixed value, commonly 15 or 20 deg). Start the engine, point a "
    "timing light at the balancer, and rotate the cam/crank trigger reference "
    "until the light reads the locked value at the balancer mark. Save the "
    "offset, then DISABLE lock timing. If base timing is off, every timing "
    "number in the map is wrong.\n"
    "5) Targets to start: idle 14.0-14.7 AFR, cruise ~14.7, WOT 12.5-13.0 AFR. "
    "Let the self-tune/learn run, then datalog and refine. Confirm fuel "
    "pressure is steady at the regulator setpoint before leaning on the tune.",
)

_SPECS = (
    "specs",
    ["torque spec", "torque specs", "torque", "ft-lb", "ft lb", "lb-ft",
     "fluid", "fluids", "oil capacity", "coolant capacity", "gear oil",
     "transmission fluid", "spec", "tighten", "bolt torque", "fill"],
    "Common torque & fluid specs (verify against the FSM for your exact year):\n"
    "Torque (LS, typical):\n"
    "- Flexplate/flywheel-to-crank: ~74 ft-lb (LS, with the correct bolts; some "
    "late LS use 22 ft-lb + 90 deg torque-angle — check your crank type).\n"
    "- Pressure plate to flywheel: ~25-37 ft-lb (per clutch maker, in a star "
    "pattern).\n"
    "- Bellhousing/adapter bolts: ~35-37 ft-lb into the block (use the adapter "
    "kit's spec and thread locker where it calls for it).\n"
    "- LS starter bolts: ~37 ft-lb.\n"
    "- Driveshaft to flange (Nissan): ~25-33 ft-lb.\n"
    "Fluids:\n"
    "- Z32 / Nissan manual trans: ~75W-90 GL-4/GL-5 gear oil, roughly 3.0-3.5 "
    "qt (fill to the side plug). Check the exact 300ZX year capacity.\n"
    "- LS engine oil: ~6 qt with filter (5W-30 typical), 5.3/6.0 truck pans "
    "vary — fill to the dipstick.\n"
    "- Cooling system: LS roughly 11-13 qt depending on radiator/lines; "
    "50/50 coolant. Burp the system.\n"
    "These are baselines — torque-to-yield and adapter-specific fasteners "
    "override anything here; always confirm in the Holley and factory manuals.",
)

_ENTRIES: List[Tuple[str, List[str], str]] = [
    _RELUCTOR,
    _WIRING,
    _DTC,
    _DRIVELINE,
    _TUNING,
    _SPECS,
]

# A short menu the handler can show on request.
TOPICS_LINE = (
    "Reference topics I have on tap (no AI needed): reluctor/trigger (24x vs "
    "58x), wiring/relay/injectors, DTCs, LS->Z32 driveline (adapter/flywheel/"
    "clutch/starter), base timing + TPS/IAC autoset, and torque/fluid specs. "
    "Ask about any of them, or anything else and I'll research it."
)


def _hits(low: str, keywords: List[str]) -> int:
    """Number of distinct keywords from this entry present in the message."""
    return sum(1 for kw in keywords if kw in low)


def _matches(low: str, keywords: List[str]) -> bool:
    return any(kw in low for kw in keywords)


def lookup(text: str) -> Optional[str]:
    """Return a single curated answer for the BEST-matching topic, else None.

    Used for an instant, zero-AI reply. When several entries match (e.g. a
    "torque spec for the flywheel bolts" question hits both the specs and the
    driveline entries), the entry with the most distinct keyword hits wins, so
    the answer matches the user's actual intent. Ties break on declaration
    order. Never raises.
    """
    try:
        low = (text or "").lower()
        if not low.strip():
            return None
        best_body: Optional[str] = None
        best_score = 0
        for _key, keywords, body in _ENTRIES:
            score = _hits(low, keywords)
            if score > best_score:
                best_score = score
                best_body = body
        return best_body
    except Exception:
        return None


def grounding_for(text: str) -> str:
    """Return curated snippet(s) relevant to the message, joined, or "".

    Used to PREPEND build-specific ground truth to the agent prompt. Returns
    every matching entry (de-duplicated, in declaration order). Never raises.
    """
    try:
        low = (text or "").lower()
        if not low.strip():
            return ""
        bodies: List[str] = []
        for _key, keywords, body in _ENTRIES:
            if _matches(low, keywords) and body not in bodies:
                bodies.append(body)
        return "\n\n".join(bodies)
    except Exception:
        return ""
