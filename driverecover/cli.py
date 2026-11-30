"""Command-line interface (same engine as the app).

  python driverecover-cli.py list
  python driverecover-cli.py analyze <source>
  python driverecover-cli.py carve   <source> -o <folder> [--types jpg,pdf,docx]
  python driverecover-cli.py image   <source> <image_file>
  python driverecover-cli.py wipe    <target> [--passes 1-35] [--no-verify]

<source>: Windows \\\\.\\PhysicalDrive1, macOS /dev/rdisk2, Linux /dev/sdb, or an image file.
"""

import argparse
import sys
import time

from . import core, disks, policy


class Bar:
    def __init__(self, label):
        self.label, self.last = label, 0

    def __call__(self, p):
        if time.time() - self.last < 0.5:
            return
        self.last = time.time()
        extra = ""
        if "found" in p:
            extra = f"found {p['found']}"
        if p.get("phase") in ("wipe", "verify"):
            extra = f"pass {p.get('pass')}/{p.get('passes')}" if p["phase"] == "wipe" else "verifying"
        eta = p.get("eta")
        sys.stderr.write(f"\r{self.label}: {p.get('pct', 0):5.1f}%  {extra}  "
                         f"{'' if eta is None else 'ETA %d min' % (eta / 60)}      ")
        sys.stderr.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="driverecover-cli", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list drives")
    a = sub.add_parser("analyze"); a.add_argument("source")
    c = sub.add_parser("carve"); c.add_argument("source"); c.add_argument("-o", "--output", required=True)
    c.add_argument("--types"); c.add_argument("--min-size", type=int, default=128)
    i = sub.add_parser("image"); i.add_argument("source"); i.add_argument("image")
    w = sub.add_parser("wipe"); w.add_argument("target"); w.add_argument("--passes", type=int, default=1)
    w.add_argument("--no-verify", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "list":
            ds, err = disks.list_disks()
            for d in ds:
                print(f"{d['path']:24} {d['kind']:9} {core.human(d['size']):>10}  {d['name']}"
                      f"{'  [SYSTEM]' if d['system'] else ''}  {' '.join(d['volumes'])}")
            if err:
                print(err)
        elif args.cmd == "analyze":
            r = core.analyze(args.source, progress=Bar("Analyzing"))
            t = sum(r["stats"].values()) or 1
            print()
            for k, v in r["stats"].items():
                print(f"  {k:7} {v / t * 100:6.2f}%")
            print(f"\n{r['verdict']['title']} {r['verdict']['message']}")
        elif args.cmd == "carve":
            policy.check_carve_output(args.output, policy.resolve_target(args.source))
            types = args.types.split(",") if args.types else None
            r = core.carve(args.source, args.output, types=types, min_size=args.min_size,
                           progress=Bar("Carving"))
            print(f"\nRecovered {r['found']} files ({core.human(r['bytes'])}) to {r['out']}")
            for k, v in sorted(r["by_type"].items()):
                print(f"  {k:7} {v}")
            print("Files named *_incomplete were truncated or had unreadable sectors (see recovery_log.csv).")
        elif args.cmd == "image":
            policy.check_image_dest(args.image, policy.resolve_target(args.source))
            r = core.make_image(args.source, args.image, progress=Bar("Imaging"))
            print(f"\nImage written ({core.human(r['size'])}), unreadable sectors zero-filled: {r['bad_sectors']}")
        elif args.cmd == "wipe":
            # same rules as the app: listed drive or image file, never the system drive,
            # the same confirmation text, and the drive taken offline first
            d = policy.resolve_target(args.target)
            plan = ", ".join(core.pattern_name(p) for p in core.pass_plan(args.passes))
            print(f"TARGET: {d['path']}  ({d.get('name', '')}, {core.human(d.get('size') or 0)})"
                  f"\nPASSES: {plan}\nALL DATA WILL BE PERMANENTLY DESTROYED.")
            if d.get("system"):
                policy.check_wipe(d, d["confirm"], args.passes)      # raises the system-drive refusal
            confirm = input(f"Type {d['confirm']} to continue: ")
            policy.check_wipe(d, confirm, args.passes)
            real = not d.get("image")
            if real:
                disks.prepare_for_wipe(d)
            try:
                r = core.wipe(d["path"], args.passes, not args.no_verify, d.get("size") or None,
                              progress=Bar("Wiping"))
            finally:
                if real:
                    try:
                        disks.finish_after_wipe(d)
                    except Exception as e:
                        print(f"\nWarning: couldn't bring the drive back online: {e}", file=sys.stderr)
            msg = {"verified": "\nVerify OK: every byte read back as written.",
                   "completed_unverified": "\nWritten but NOT verified (--no-verify). This is not proof of a wipe.",
                   "failed": f"\nVERIFY FAILED in {r['bad_regions']} region(s)"
                             f" ({r['unreadable_regions']} unreadable). Treat the drive as NOT sanitized."}[r["status"]]
            print(msg)
            if r["status"] == "failed":
                sys.exit(2)
    except policy.Refused as e:
        sys.exit(f"Refused: {e}")
    except PermissionError:
        sys.exit("Permission denied: run as Administrator (Windows) or with sudo (macOS/Linux).")
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")


if __name__ == "__main__":
    main()
