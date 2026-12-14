"""
WyzeSense USB dongle device discovery.

Shared between the hub and the remote — this module must remain free of any
other ws2m imports.  Docker images and release packages place it flat
alongside the hub/remote code, so imports are bare (``import device_discovery``).

The WyzeSense bridge dongle enumerates as a USB HID device with vendor 1a86
(QinHeng Electronics) and product e024.
"""

import glob
import os
import stat
import time

DONGLE_USB_VENDOR = "1a86"
DONGLE_USB_PRODUCT = "e024"


# USBDEVFS_RESET = _IO('U', 20). Drops the device and lets the kernel re-enumerate it.
_USBDEVFS_RESET = 21780


def reset_usb_dongle(device_path: str, logger=None) -> str | None:
    """Power-cycle one dongle at the USB level and return its new hidraw path.

    A process restart does not clear a wedged WyzeSense radio. Resetting the
    USB device is the closest software equivalent of unplugging it. Returns
    the hidraw path to reopen, or None when the reset could not be performed
    or the device did not come back.
    """
    sysfs = _hidraw_sysfs(device_path)
    usb = _usb_device_sysfs(sysfs) if sysfs else None
    if not usb:
        if logger:
            logger.warning(f"No USB device sysfs entry for {device_path}")
        return None
    port = os.path.basename(usb)
    if not _reset_usb_device(usb, logger):
        return None
    deadline = time.time() + 15
    while time.time() < deadline:
        time.sleep(0.5)
        found = _hidraw_for_usb_port(port)
        if found:
            if logger:
                logger.warning(f"USB dongle {port} reset; hidraw is now {found}")
            return found
    if logger:
        logger.error(f"USB dongle {port} did not re-enumerate after reset")
    return None


def _hidraw_sysfs(device_path: str) -> str | None:
    """Return the /sys/class/hidraw entry for a /dev hidraw node or udev alias."""
    name = os.path.basename(device_path)
    candidate = os.path.join("/sys/class/hidraw", name)
    if os.path.isdir(candidate):
        return candidate
    try:
        st = os.stat(device_path)
    except OSError:
        return None
    major, minor = os.major(st.st_rdev), os.minor(st.st_rdev)
    for hidraw in glob.glob("/sys/class/hidraw/hidraw*"):
        try:
            with open(os.path.join(hidraw, "dev")) as handle:
                dev_major, dev_minor = map(int, handle.read().split(":"))
        except (OSError, ValueError):
            continue
        if dev_major == major and dev_minor == minor:
            return hidraw
    return None


def _usb_device_sysfs(hidraw_sysfs: str) -> str | None:
    """Walk up from a hidraw sysfs dir to the USB device that has busnum."""
    path = os.path.realpath(hidraw_sysfs)
    while path != "/":
        if os.path.exists(os.path.join(path, "busnum")) and os.path.exists(os.path.join(path, "idVendor")):
            return path
        path = os.path.dirname(path)
    return None


def _hidraw_for_usb_port(port: str) -> str | None:
    """Return the /dev node for the WyzeSense dongle currently on USB port *port*."""
    for hidraw in glob.glob("/sys/class/hidraw/hidraw*"):
        usb = _usb_device_sysfs(hidraw)
        if usb is None or os.path.basename(usb) != port:
            continue
        try:
            with open(os.path.join(usb, "idVendor")) as handle:
                vendor = handle.read().strip().lower()
            with open(os.path.join(usb, "idProduct")) as handle:
                product = handle.read().strip().lower()
        except OSError:
            continue
        if vendor != DONGLE_USB_VENDOR or product != DONGLE_USB_PRODUCT:
            continue
        try:
            with open(os.path.join(hidraw, "dev")) as handle:
                major, minor = map(int, handle.read().split(":"))
        except (OSError, ValueError):
            continue
        return _find_dev_node(os.path.basename(hidraw), major, minor)
    return None


def _reset_usb_device(usb_sysfs: str, logger=None) -> bool:
    """Issue USBDEVFS_RESET, then fall back to an authorized toggle."""
    try:
        with open(os.path.join(usb_sysfs, "busnum")) as handle:
            bus = int(handle.read().strip())
        with open(os.path.join(usb_sysfs, "devnum")) as handle:
            devnum = int(handle.read().strip())
    except (OSError, ValueError):
        return _cycle_authorized(usb_sysfs, logger)

    node = f"/dev/bus/usb/{bus:03d}/{devnum:03d}"
    try:
        import fcntl

        fd = os.open(node, os.O_WRONLY)
        try:
            fcntl.ioctl(fd, _USBDEVFS_RESET)
        finally:
            os.close(fd)
        return True
    except OSError as exc:
        if logger:
            logger.warning(f"USB reset ioctl failed for {node}: {exc}")
        return _cycle_authorized(usb_sysfs, logger)


def _cycle_authorized(usb_sysfs: str, logger=None) -> bool:
    """Drop and restore USB authorization, which re-enumerates the device."""
    auth = os.path.join(usb_sysfs, "authorized")
    try:
        with open(auth, "w") as handle:
            handle.write("0\n")
        time.sleep(1)
        with open(auth, "w") as handle:
            handle.write("1\n")
        return True
    except OSError as exc:
        if logger:
            logger.warning(f"Could not power-cycle USB device via {auth}: {exc}")
        return False


def find_all_dongle_devices() -> list[str]:
    """Scan /sys/class/hidraw for WyzeSense dongles.

    Returns exactly one /dev path per physical dongle.  The canonical
    /dev/hidrawN node is preferred when present; otherwise /dev is scanned
    recursively for a character device with a matching major/minor — this is
    what makes bind-mounted udev directories (e.g. /dev/ws2m-dongles/) work
    inside containers that have no direct device passthrough.
    """
    devices = []

    for hidraw in glob.glob("/sys/class/hidraw/hidraw*"):
        try:
            # Walk upward until idVendor exists
            path = os.path.realpath(hidraw)
            while path != "/" and not os.path.exists(os.path.join(path, "idVendor")):
                path = os.path.dirname(path)
            if path == "/":
                continue

            # Check vendor/product
            with open(os.path.join(path, "idVendor")) as f:
                vendor = f.read().strip().lower()
            with open(os.path.join(path, "idProduct")) as f:
                product = f.read().strip().lower()
            if vendor != DONGLE_USB_VENDOR or product != DONGLE_USB_PRODUCT:
                continue

            # Read major/minor
            with open(os.path.join(hidraw, "dev")) as f:
                major, minor = map(int, f.read().split(":"))

            device_path = _find_dev_node(os.path.basename(hidraw), major, minor)
            if device_path is not None:
                devices.append(device_path)

        except OSError:
            continue

    return devices


def _device_matches(path: str, major: int, minor: int) -> bool:
    """Return True if *path* is a character device with the given major/minor."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == major and os.minor(st.st_rdev) == minor


def _find_dev_node(kernel_name: str, major: int, minor: int, dev_root: str = "/dev") -> str | None:
    """Return one *dev_root* path for the character device (*major*, *minor*).

    Prefers the canonical <dev_root>/<kernel_name> node; falls back to a
    recursive scan of *dev_root*.  Returning a single path per device prevents
    opening the same dongle twice when it is reachable via both its canonical
    node and a udev-created alias (e.g. /dev/ws2m-dongles/hidrawN).
    """
    canonical = os.path.join(dev_root, kernel_name)
    if _device_matches(canonical, major, minor):
        return canonical

    stack = [dev_root]
    while stack:
        try:
            for entry in os.scandir(stack.pop()):
                if entry.is_dir(follow_symlinks=False):
                    # Skip irrelevant dirs
                    if not entry.name.startswith(("pts", "shm", "mqueue")):
                        stack.append(entry.path)
                    continue
                if _device_matches(entry.path, major, minor):
                    return entry.path
        except OSError:
            pass

    return None


def list_char_devices(directory: str) -> list[str]:
    """Return sorted paths of all character devices directly inside *directory*.

    Used when the configured dongle value is a directory (e.g. a udev-managed
    /dev/ws2m-dongles/ folder bind-mounted into the container).
    """
    devices: list[str] = []
    try:
        for entry in os.scandir(directory):
            try:
                st = entry.stat(follow_symlinks=True)
            except OSError:
                continue
            if stat.S_ISCHR(st.st_mode):
                devices.append(entry.path)
    except OSError:
        return []
    return sorted(devices)
