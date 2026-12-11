"""All tunable values for the simulation in one place."""
BATCH = 500              # GPUs per batch
HBM_PER_GPU = 8
BUFFER_DAYS = 14
CONFIRM_AFTER_DAYS = 20
ARRIVAL_EVERY_DAYS = 10
MAX_ONGOING = 8
PLAN_MAX_FACTOR = 2.0    # a plan may be 0.5x to 2.0x the forecast
PLAN_MIN_FACTOR = 0.5
LEAD = {"tsmc": 30, "hynix": 15, "samsung": 15, "cowos": 5, "assembly": 4}
CAPACITY = {"tsmc": 1500, "hynix": 8000, "samsung": 6000, "cowos": 3}  # per day; cowos = batches started
SHIP_BASE_DAYS = 3
SHIP_KM_PER_DAY = 2000
DISRUPTION_CHANCE = 0.012  # per day
DISRUPTION_DAYS = (7, 21)
DEFAULT_SEED = 7
DB_PATH = "jensen.db"
import os

MODEL = os.environ.get("JENSEN_MODEL", "claude-opus-5-5")
PORT = int(os.environ.get("JENSEN_PORT", "8321"))
AGENT_EFFORT = os.environ.get("JENSEN_EFFORT", "low")   # low | medium | high | xhigh | max

# id: (location, lat, lon)
SITES = {
    "hynix": ("Icheon, South Korea", 37.28, 127.44),
    "samsung": ("Pyeongtaek, South Korea", 36.99, 127.11),
    "tsmc": ("Tainan, Taiwan", 23.0, 120.2),
    "cowos": ("Taichung, Taiwan", 24.15, 120.67),
    "assembly_tw": ("Taoyuan, Taiwan", 24.99, 121.3),
    "assembly_mx": ("Guadalajara, Mexico", 20.67, -103.35),
}
