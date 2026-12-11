"""The supply-chain graph: its nodes, the route each recipient type takes, and distances."""
from math import asin, ceil, cos, radians, sin, sqrt

from . import config

NODES = ["planning", "hynix", "samsung", "tsmc", "cowos", "assembly", "shipping",
         "distributor", "oem_odm", "direct"]

# Stages a batch passes through after it is started. OEM/ODM customers do their own assembly.
ROUTES = {
    "oem_odm": ["cowos", "shipping"],
    "distributor": ["cowos", "assembly", "shipping"],
    "direct": ["cowos", "assembly", "shipping"],
}

SUPPLIERS = ["tsmc", "hynix", "samsung"]
HBM = ["hynix", "samsung"]


def km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance (haversine)."""
    p1, p2 = radians(lat1), radians(lat2)
    a = sin((p2 - p1) / 2) ** 2 + cos(p1) * cos(p2) * sin(radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371 * asin(sqrt(a))


def ship_days(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    return config.SHIP_BASE_DAYS + ceil(km(lat1, lon1, lat2, lon2) / config.SHIP_KM_PER_DAY)


def assembly_site(customer_lon: float) -> str:
    return "assembly_mx" if customer_lon < -30 else "assembly_tw"


def site_latlon(site: str) -> tuple[float, float]:
    _, lat, lon = config.SITES[site]
    return lat, lon
