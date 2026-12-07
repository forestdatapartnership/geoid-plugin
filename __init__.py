# -*- coding: utf-8 -*-


def classFactory(iface):
    from .geoid_plugin import GeoIdPlugin
    return GeoIdPlugin(iface)
