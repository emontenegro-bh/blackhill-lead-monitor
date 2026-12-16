#!/usr/bin/env python3
"""Self-contained check for the FW dispatch description cleanup.

Run: python3 scripts/fw-description-cleanup-check.py
Uses a made-up work order; asserts the run-on duplicate, '?' placeholder run
and mid-line sign-off are gone, and that a non-repeating order is untouched.
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
spec = importlib.util.spec_from_file_location("fwmon", os.path.join(HERE, "fw-irrigation-monitor.py"))
mon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mon)
import fw_opportunity as fo

BODY = ('Per 309, Routine irrigation plumber need it. Crew damaged irrigation, at 1234 Example Oak Trl. '
        'Plumber will need 6ft of 1"PVC, 2 couplings, and sprinkler head.')
WO = "26-000000"
RAW = (f"{BODY} WO#: {WO} Thank you, Pat Example " + " ".join(["?"] * 30) + "\n\n"
       f"{BODY}\n\nWO#: {WO}")


def run(text, wo=WO):
    return fo.description_lines(mon.dispatch_detail(text, limit=4000).replace("\n\n", "\n"), wo)


if __name__ == "__main__":
    got = run(RAW)
    print("BEFORE:", [l for l in RAW.split("\n") if l.strip()])
    print("AFTER: ", got)
    assert got == [BODY, f"WO#: {WO}"], got
    assert "?" not in " ".join(got) and "Thank" not in " ".join(got)
    # '?' only line and placeholder runs
    assert fo.clean_dispatch_line("? ? ?") == ""
    assert fo.clean_dispatch_line("Check zone 3 ? ? ? ?") == "Check zone 3"
    # a single '?' and ordinary 'thanks to' are kept
    assert fo.clean_dispatch_line("Who owns the meter ? Call first") == "Who owns the meter ? Call first"
    assert fo.clean_dispatch_line("Gate open thanks to the owner") == "Gate open thanks to the owner"
    assert fo.clean_dispatch_line("Fix head. Thanks, Pat") == "Fix head."
    # a non-repeating order passes untouched
    plain = "Broken head at 1234 Example Oak Trl, zone 2 does not run.\nWO#: 26-000001"
    assert run(plain, "26-000001") == plain.split("\n"), run(plain, "26-000001")
    print("OK")
