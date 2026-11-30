"""Safety rules shared by the app (server.py) and the command line (cli.py).

Every destructive or write-producing action goes through these checks, so the CLI can't do
something the app would refuse (review finding F01), and "can't tell" always means "refuse"
(finding F03).
"""

import os

from . import disks


class Refused(ValueError):
    pass


def require_other_drive(folder, d, message):
    """Refuse if `folder` is on source drive `d`, or if that can't be determined."""
    if d.get("image"):
        return      # source is an image file: any folder is fine (make_image/carve check the file itself)
    same = disks.same_device(folder, d)
    if same is None:
        raise Refused("DriveRecover couldn't confirm that this folder is on a different drive from the "
                      "source, so it won't write there. Choose a folder on another drive.")
    if same:
        raise Refused(message)


def check_carve_output(out, d):
    require_other_drive(out, d, "That folder is on the drive you're recovering from. Saving there would "
                                "overwrite the very files you're trying to get back. Choose a folder on "
                                "a different drive.")


def check_image_dest(dest, d):
    if os.path.exists(dest) and not os.path.isfile(dest):
        raise Refused("The image destination must be a file, not a drive or folder.")
    if os.path.abspath(dest) == os.path.abspath(d["path"]):
        raise Refused("The image can't be written onto the source.")
    require_other_drive(os.path.dirname(dest) or ".", d,
                        "The image must be saved on a different drive from the one you're copying.")


def check_wipe(d, confirm, passes):
    if not 1 <= passes <= 35:
        raise Refused("Passes must be between 1 and 35.")
    if (confirm or "").strip() != d["confirm"]:
        raise Refused(f'Type {d["confirm"]} exactly to confirm.')
    if d.get("system"):
        raise Refused("This is the drive your computer is running from. To wipe it, boot from "
                      "a USB stick instead.")


def resolve_target(path, listed=None):
    """CLI: map a path to the same disk record the app uses (system flag, volumes, confirm text).
    A path that is neither a listed drive nor an existing regular file is refused."""
    if listed is None:
        listed, _err = disks.list_disks()
    norm = (lambda p: p.lower()) if disks.SYSTEM == "windows" else (lambda p: p)
    for d in listed:
        if norm(d["path"]) == norm(path):
            return d
    if os.path.isfile(path):
        return {"id": "img:" + path, "path": path, "name": os.path.basename(path),
                "size": os.path.getsize(path), "kind": "Image", "volumes": [], "system": False,
                "confirm": "WIPE " + os.path.basename(path).upper(), "image": True}
    raise Refused(f"{path} isn't a drive DriveRecover can see (run `list`) or an image file.")
