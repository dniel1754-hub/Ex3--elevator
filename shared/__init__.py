"""Shared, MicroPython-compatible core of the Smart Elevator Allocation System.

Everything inside this package must run unchanged on CPython 3.x and on
MicroPython (ESP32).  Rules:
  * plain classes with ``__slots__``
  * only ``math`` and ``json`` from the standard library
  * no dataclasses / abc / enum / typing / third-party imports
"""

VERSION = "1.0.0"
