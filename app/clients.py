"""HTTP clients for Spoolman, Moonraker and Bambuddy."""
from typing import Any, Optional

import httpx

LANE_NS = "lane_data"


class Spoolman:
    def __init__(self, client: httpx.AsyncClient, base_url: str):
        self.client = client
        self.base = base_url

    async def spool(self, spool_id: int) -> Optional[dict]:
        r = await self.client.get(f"{self.base}/api/v1/spool/{spool_id}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def spools(self, location: Optional[str] = None) -> list[dict]:
        params = {"allow_archived": "false"}
        if location is not None:
            params["location"] = location
        r = await self.client.get(f"{self.base}/api/v1/spool", params=params)
        r.raise_for_status()
        return r.json()

    async def set_location(self, spool_id: int, location: Optional[str]) -> None:
        """None clears the location."""
        r = await self.client.patch(f"{self.base}/api/v1/spool/{spool_id}", json={"location": location})
        r.raise_for_status()

    # Used by the intake page (adding spools, TD-1 readings) ------------------------------

    async def _json(self, method: str, path: str, **kw) -> Any:
        r = await self.client.request(method, f"{self.base}{path}", **kw)
        if r.status_code >= 400:
            raise SpoolmanError(r.status_code, _message(r))
        return r.json()

    async def vendors(self) -> list[dict]:
        return await self._json("GET", "/api/v1/vendor")

    async def create_vendor(self, name: str) -> dict:
        return await self._json("POST", "/api/v1/vendor", json={"name": name})

    async def filaments(self) -> list[dict]:
        return await self._json("GET", "/api/v1/filament")

    async def filament(self, filament_id: int) -> dict:
        return await self._json("GET", f"/api/v1/filament/{filament_id}")

    async def create_filament(self, data: dict) -> dict:
        return await self._json("POST", "/api/v1/filament", json=data)

    async def update_filament(self, filament_id: int, data: dict) -> dict:
        """PATCH; an "extra" dict only replaces the keys it names (Spoolman keeps the others)."""
        return await self._json("PATCH", f"/api/v1/filament/{filament_id}", json=data)

    async def create_spool(self, data: dict) -> dict:
        return await self._json("POST", "/api/v1/spool", json=data)

    async def fields(self, entity: str) -> list[dict]:
        return await self._json("GET", f"/api/v1/field/{entity}")

    async def create_field(self, entity: str, key: str, data: dict) -> list[dict]:
        return await self._json("POST", f"/api/v1/field/{entity}/{key}", json=data)

    async def external_materials(self) -> list[dict]:
        return await self._json("GET", "/api/v1/external/material")

    async def search_external(self, query: str, limit: int = 30) -> list[dict]:
        """SpoolmanDB, Spoolman's community filament catalogue. Spoolman 0.27+ searches it
        server-side; older versions only serve the whole catalogue, so filter that here."""
        r = await self.client.get(f"{self.base}/api/v1/external/filament/search",
                                  params={"query": query, "limit": limit})
        if r.status_code not in (404, 405, 422):
            if r.status_code >= 400:
                raise SpoolmanError(r.status_code, _message(r))
            return r.json()
        words = query.lower().split()
        everything = await self._json("GET", "/api/v1/external/filament", timeout=30.0)
        hits = [f for f in everything
                if all(w in f"{f.get('manufacturer', '')} {f.get('name', '')} {f.get('material', '')}".lower()
                       for w in words)]
        return hits[:limit]


class SpoolmanError(Exception):
    """Spoolman refused a request; `message` is Spoolman's own explanation when it gave one."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _message(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return f"HTTP {r.status_code}"
    if isinstance(body, dict):
        msg = body.get("message") or body.get("detail")
        if isinstance(msg, list):   # FastAPI validation errors
            msg = "; ".join(str(m.get("msg", m)) if isinstance(m, dict) else str(m) for m in msg)
        if msg:
            return str(msg)[:300]
    return f"HTTP {r.status_code}"


class Moonraker:
    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str = ""):
        self.client = client
        self.base = base_url
        self.headers = {"X-Api-Key": api_key} if api_key else {}

    async def lane_data(self) -> dict[str, Any]:
        r = await self.client.get(f"{self.base}/server/database/item",
                                  params={"namespace": LANE_NS}, headers=self.headers)
        if r.status_code == 404:  # namespace does not exist yet
            return {}
        r.raise_for_status()
        return r.json().get("result", {}).get("value") or {}

    async def put_lane(self, key: str, value: dict) -> None:
        r = await self.client.post(f"{self.base}/server/database/item", headers=self.headers,
                                   json={"namespace": LANE_NS, "key": key, "value": value})
        r.raise_for_status()

    async def delete_lane(self, key: str) -> None:
        r = await self.client.delete(f"{self.base}/server/database/item",
                                     params={"namespace": LANE_NS, "key": key}, headers=self.headers)
        if r.status_code != 404:
            r.raise_for_status()

    async def gcode(self, script: str) -> None:
        r = await self.client.post(f"{self.base}/printer/gcode/script", headers=self.headers,
                                   json={"script": script})
        r.raise_for_status()


class Bambuddy:
    """Bambuddy's Spoolman-mode slot assignments. Assigning also configures the AMS slot over
    MQTT (type, colour, preset, K-profile), as Bambuddy's own UI does. The API key needs
    "Manage inventory" for writes and "Read status" for reads."""
    PATH = "/api/v1/spoolman/inventory/slot-assignments"

    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str = ""):
        self.client = client
        self.base = base_url
        self.headers = {"X-API-Key": api_key} if api_key else {}

    async def slots(self, printer_id: int) -> dict[tuple[int, int], int]:
        """{(ams_id, tray_id): spoolman spool id} for one Bambuddy printer."""
        r = await self.client.get(f"{self.base}{self.PATH}/all", params={"printer_id": printer_id},
                                  headers=self.headers)
        r.raise_for_status()
        return {(int(a["ams_id"]), int(a["tray_id"])): int(a["spoolman_spool_id"]) for a in r.json()}

    async def assign(self, printer_id: int, ams_id: int, tray_id: int, spool_id: int) -> None:
        # move=True: the spool also leaves any other AMS slot, in the same transaction.
        r = await self.client.post(f"{self.base}{self.PATH}", headers=self.headers,
                                   json={"spoolman_spool_id": spool_id, "printer_id": printer_id,
                                         "ams_id": ams_id, "tray_id": tray_id, "move": True},
                                   timeout=20.0)  # waits on the printer's MQTT round trip
        r.raise_for_status()

    async def unassign(self, spool_id: int) -> None:
        """Take the spool out of whatever AMS slot it is in (a no-op if it's in none)."""
        r = await self.client.delete(f"{self.base}{self.PATH}/{spool_id}", headers=self.headers)
        if r.status_code != 404:
            r.raise_for_status()


def lane_entry(tool: int, spool: dict) -> dict:
    """The lane_data record Orca's Moonraker agent and slot-sync plugins read."""
    fil = spool.get("filament") or {}
    vendor = (fil.get("vendor") or {}).get("name")
    color = fil.get("color_hex") or (fil.get("multi_color_hexes") or "").split(",")[0]
    entry = {
        "lane": str(tool),                 # Orca parses this string as the 0-based slot
        "spool_id": spool["id"],
        "material": fil.get("material") or "",
        "color": ("#" + color.lstrip("#")) if color else "",
        "vendor_name": vendor,
        "name": fil.get("name"),
        "nozzle_temp": fil.get("settings_extruder_temp"),
        "bed_temp": fil.get("settings_bed_temp"),
    }
    # Orca only matches a *string* filament_id to a preset; numeric ids are ignored, so only an
    # explicit Spoolman extra field "orca_filament_id" (on the spool or its filament) is passed on.
    fid = _extra(spool, "orca_filament_id") or _extra(fil, "orca_filament_id")
    if fid:
        entry["filament_id"] = fid
    return {k: v for k, v in entry.items() if v is not None}


def _extra(obj: dict, key: str) -> Optional[str]:
    raw = (obj.get("extra") or {}).get(key)
    if not raw:
        return None
    # Spoolman stores extra-field values JSON-encoded, so a text field arrives as '"GFL99"'.
    return raw.strip().strip('"') or None


def material_and_name(fil: dict) -> str:
    """"PLA Jade White" from material PLA + name "Jade White", without repeating the material when
    the name already starts with it ("PETG Dark Purple", not "PETG PETG Dark Purple")."""
    material = (fil.get("material") or "").strip()
    name = (fil.get("name") or "").strip()
    m, n = material.casefold(), name.casefold()
    if not material or n == m or n.startswith(m + " "):
        return name or material
    return f"{material} {name}".strip()


def spool_label(spool: dict) -> str:
    fil = spool.get("filament") or {}
    vendor = (fil.get("vendor") or {}).get("name")
    parts = [p for p in (vendor, material_and_name(fil)) if p]
    return " ".join(parts) or f"Spool {spool.get('id')}"
