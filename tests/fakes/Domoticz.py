"""Minimal stand-in for the Domoticz plugin API, for the unit tests only."""
LOG = []
DEVICES = {}
IMAGES = {}


def Log(message):
    LOG.append(("Log", message))


def Error(message):
    LOG.append(("Error", message))


def Status(message):
    LOG.append(("Status", message))


def Debugging(level):
    pass


def Heartbeat(seconds):
    pass


def reset():
    LOG.clear()
    DEVICES.clear()
    IMAGES.clear()


class Device:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.nValue = 0
        self.sValue = ""
        self.Image = kwargs.get("Image", 0)
        self.Options = kwargs.get("Options", {})

    def Create(self):
        DEVICES[self.Unit] = self

    def Update(self, nValue=None, sValue=None, Image=None, **kwargs):
        if nValue is not None:
            self.nValue = nValue
        if sValue is not None:
            self.sValue = sValue
        if Image is not None:
            self.Image = Image

    def Delete(self):
        DEVICES.pop(self.Unit, None)


class _ImageEntry:
    def __init__(self, image_id):
        self.ID = image_id


class Image:
    """Creating an icon pack registers its Base, read from the zip's icons.txt."""

    def __init__(self, filename):
        self.filename = filename

    def Create(self):
        import os
        import sys
        import zipfile
        plugin_dir = os.path.dirname(os.path.abspath(sys.modules["__main__"].__file__))
        for candidate in (self.filename, os.path.join(os.getcwd(), self.filename),
                          os.path.join(plugin_dir, self.filename)):
            if os.path.exists(candidate):
                with zipfile.ZipFile(candidate) as archive:
                    for line in archive.read("icons.txt").decode().splitlines():
                        if line.strip():
                            IMAGES[line.split(";")[0]] = _ImageEntry(100 + len(IMAGES))
                return
