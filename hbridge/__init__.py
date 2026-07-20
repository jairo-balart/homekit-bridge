"""homekit-bridge: a minimal, extensible HomeKit bridge (Homebridge-style) in Python.

The core builds a HAP-python AccessoryDriver and loads "platforms" (plugins)
declared in the configuration file. Each platform provides one or more HomeKit
accessories.
"""

__version__ = "1.0.0"
__author__ = "Jairo Balart"
__license__ = "MIT"

__all__ = ["__author__", "__license__", "__version__"]
