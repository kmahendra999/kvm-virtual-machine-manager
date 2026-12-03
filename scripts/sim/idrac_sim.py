#!/usr/bin/env python3
"""A small iDRAC simulator for testing the portal's Hardware section without real servers.

It answers the Redfish requests the portal sends, the way an iDRAC8 or iDRAC9 does, and keeps
state in memory: switching the server off really shows it as off, logs and jobs grow, the
identify light stays on. It is a test tool written from Dell's published Redfish API; it is
not a copy of iDRAC and behaviour on a real server must still be checked on a real server.

    SIM_MODEL=r740 SIM_PORT=8443 SIM_USER=root SIM_PASSWORD=... python3 idrac_sim.py

Models: r730 (iDRAC8), r640, r740, r750, r750xa, r7625 (iDRAC9). HTTPS with a self-signed
certificate that is made at start, like a real iDRAC has.
"""
import base64
import copy
import hmac
import json
import os
import subprocess
import tempfile
import threading
import time

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

MODELS = {
    #          generation, controller firmware, model, BIOS, CPU, sockets, cores, DIMMs x GB, RAID controller, licence
    "r730":   ("13G", "2.86.86.86", "PowerEdge R730", "2.19.0", "Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz", 2, 14, (8, 16), "PERC H730 Mini", "iDRAC8 Enterprise License"),
    "r640":   ("14G", "7.00.00.172", "PowerEdge R640", "2.19.1", "Intel(R) Xeon(R) Gold 6248 CPU @ 2.50GHz", 2, 20, (12, 32), "PERC H740P Mini", "iDRAC9 Enterprise License"),
    "r740":   ("14G", "7.00.00.172", "PowerEdge R740", "2.19.1", "Intel(R) Xeon(R) Gold 6230 CPU @ 2.10GHz", 2, 20, (12, 32), "PERC H740P Mini", "iDRAC9 Datacenter License"),
    "r750":   ("15G", "7.00.00.172", "PowerEdge R750", "1.12.1", "Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz", 2, 32, (16, 32), "PERC H755 Front", "iDRAC9 Datacenter License"),
    "r750xa": ("15G", "7.00.00.172", "PowerEdge R750xa", "1.12.1", "Intel(R) Xeon(R) Platinum 8358 CPU @ 2.60GHz", 2, 32, (16, 64), "PERC H755 Front", "iDRAC9 Datacenter License"),
    "r7625":  ("16G", "7.10.30.00", "PowerEdge R7625", "1.6.10", "AMD EPYC 9354 32-Core Processor", 2, 32, (12, 64), "PERC H965i Front", "iDRAC9 Datacenter License"),
}
MODEL = os.environ.get("SIM_MODEL", "r740")
PORT = int(os.environ.get("SIM_PORT", "8443"))
USER = os.environ.get("SIM_USER", "root")
PASSWORD = os.environ.get("SIM_PASSWORD", "")
GEN, FIRMWARE, MODEL_NAME, BIOS, CPU, SOCKETS, CORES, (DIMMS, DIMM_GB), RAID, LICENSE = MODELS[MODEL]
IDRAC8 = GEN == "13G"
SERIAL = sum(ord(ch) * (i + 7) for i, ch in enumerate(MODEL))       # the same pretend server on every start
TAG = "".join("BCDFGHJKLMNPQRSTVWXYZ0123456789"[(SERIAL * (i + 3) * 7919) % 31] for i in range(7))
RESET_TYPES = ["On", "ForceOff", "ForceRestart", "GracefulShutdown", "PushPowerButton", "Nmi"] + ([] if IDRAC8 else ["GracefulRestart", "PowerCycle"])

lock = threading.Lock()
state = {"power": "On", "led": False, "asset_tag": "", "boot_target": "None", "boot_enabled": "Disabled",
         "sel": [], "lc": [], "jobs": [], "next_log": 1, "started": time.time()}


CONTROLLER = "RAID.Integrated.1-1"
RAID_LEVELS = [] if IDRAC8 else ["RAID0", "RAID1", "RAID5", "RAID6", "RAID10"]      # the older controller only shows its storage over Redfish
GIB = 1024 ** 3


def drive_id(bay: int) -> str:
    return "Disk.Bay.%d:Enclosure.Internal.0-1:%s" % (bay, CONTROLLER)


# Eight bays: two SSDs mirrored for the operating system, four disks in a RAID 5 for data, two disks free.
state["drives"] = {drive_id(bay): {"bay": bay, "bytes": (447 if bay < 2 else 1676) * GIB, "media": "SSD" if bay < 2 else "HDD", "protocol": "SATA" if bay < 2 else "SAS",
                                   "spare": False, "blink": False} for bay in range(8)}
state["volumes"] = {
    "Disk.Virtual.0:" + CONTROLLER: {"name": "OS", "level": "RAID1", "drives": [drive_id(0), drive_id(1)], "bytes": 447 * GIB},
    "Disk.Virtual.1:" + CONTROLLER: {"name": "Data", "level": "RAID5", "drives": [drive_id(b) for b in range(2, 6)], "bytes": 3 * 1676 * GIB},
}


def usable_bytes(level: str, sizes: list) -> int:
    """How much room a RAID level leaves, or 0 when that many disks do not fit the level."""
    count, smallest = len(sizes), min(sizes) if sizes else 0
    if level == "RAID0" and count >= 1:
        return smallest * count
    if level == "RAID1" and count == 2:
        return smallest
    if level == "RAID5" and count >= 3:
        return smallest * (count - 1)
    if level == "RAID6" and count >= 4:
        return smallest * (count - 2)
    if level == "RAID10" and count >= 4 and count % 2 == 0:
        return smallest * count // 2
    return 0


# BIOS settings: name -> (label, menu, kind, value, choices or None, read-only). A change waits until the next restart.
BIOS_SETTINGS = {
    "SystemModelName": ("System Model Name", "System Information", "String", MODEL_NAME, None, True),
    "SystemBiosVersion": ("System BIOS Version", "System Information", "String", BIOS, None, True),
    "BootMode": ("Boot Mode", "Boot Settings", "Enumeration", "Uefi", [("Uefi", "UEFI"), ("Bios", "BIOS")], False),
    "LogicalProc": ("Logical Processor", "Processor Settings", "Enumeration", "Enabled", [("Enabled", "Enabled"), ("Disabled", "Disabled")], False),
    "ProcVirtualization": ("Virtualization Technology", "Processor Settings", "Enumeration", "Enabled", [("Enabled", "Enabled"), ("Disabled", "Disabled")], False),
    "SriovGlobalEnable": ("SR-IOV Global Enable", "Integrated Devices", "Enumeration", "Disabled", [("Enabled", "Enabled"), ("Disabled", "Disabled")], False),
    "EmbSata": ("Embedded SATA", "SATA Settings", "Enumeration", "AhciMode", [("AhciMode", "AHCI Mode"), ("RaidMode", "RAID Mode"), ("Off", "Off")], False),
    "SysProfile": ("System Profile", "System Profile Settings", "Enumeration", "PerfPerWattOptimizedDapc",
                   [("PerfPerWattOptimizedDapc", "Performance Per Watt (DAPC)"), ("PerfOptimized", "Performance"), ("Custom", "Custom")], False),
    "AcPwrRcvry": ("AC Power Recovery", "System Security", "Enumeration", "Last", [("Last", "Last"), ("On", "On"), ("Off", "Off")], False),
    "AcPwrRcvryUserDelay": ("User Defined Delay (60 s to 600 s)", "System Security", "Integer", 60, None, False),
    "TpmSecurity": ("TPM Security", "System Security", "Enumeration", "On", [("On", "On"), ("Off", "Off")], False),
    "SecureBoot": ("Secure Boot", "System Security", "Enumeration", "Disabled", [("Enabled", "Enabled"), ("Disabled", "Disabled")], False),
    "MemTest": ("System Memory Testing", "Memory Settings", "Enumeration", "Disabled", [("Enabled", "Enabled"), ("Disabled", "Disabled")], False),
    "NumLock": ("Keyboard NumLock", "Miscellaneous Settings", "Enumeration", "On", [("On", "On"), ("Off", "Off")], False),
    "AssetTag": ("Asset Tag", "Miscellaneous Settings", "String", "", None, False),
}
state["bios"] = {name: spec[3] for name, spec in BIOS_SETTINGS.items()}
state["bios_pending"] = {}
state["boot_order"] = ["Boot0001", "Boot0002", "Boot0003"]
state["boot_order_pending"] = None
BOOT_NAMES = {"Boot0001": "Integrated RAID Controller 1: Windows Boot Manager", "Boot0002": "PXE Device 1: Integrated NIC 1 Port 1 Partition 1", "Boot0003": "Virtual Optical Drive"}
state["power_cap"] = None
state["ps_policy"] = "A/B Grid Redundant"
PS_POLICIES = ["Not Redundant", "A/B Grid Redundant"]
state["media"] = {"CD": {"image": None, "types": ["CD", "DVD"]}, "RemovableDisk": {"image": None, "types": ["USBStick"]}}
state["exports"] = {}


# The controller's own settings ("attributes"): name -> (kind, value). Kinds: switch (Enabled/Disabled), ip, port, text, number low-high, or a list of choices.
SWITCH = ["Enabled", "Disabled"]
SETTINGS = {
    "IPv4.1.Enable": (SWITCH, "Enabled"), "IPv4.1.DHCPEnable": (SWITCH, "Disabled"), "IPv4.1.Address": ("ip", "100.101.4.%d" % (SERIAL % 200 + 20)), "IPv4.1.Netmask": ("ip", "255.255.255.0"),
    "IPv4.1.Gateway": ("ip", "100.101.4.1"), "IPv4.1.DNS1": ("ip", "100.101.4.5"), "IPv4.1.DNS2": ("ip", "0.0.0.0"), "NIC.1.DNSRacName": ("text", "idrac-" + TAG), "NIC.1.DNSDomainName": ("text", ""),
    "NIC.1.Selection": (["Dedicated", "LOM1", "LOM2"], "Dedicated"), "NIC.1.VLanEnable": (SWITCH, "Disabled"), "NIC.1.VLanID": ("number 1-4094", 1),
    "WebServer.1.Enable": (SWITCH, "Enabled"), "WebServer.1.HttpsPort": ("port", 443), "WebServer.1.Timeout": ("number 60-10800", 1800), "SSH.1.Enable": (SWITCH, "Enabled"), "SSH.1.Port": ("port", 22),
    "IPMILan.1.Enable": (SWITCH, "Disabled"), "SNMP.1.AgentEnable": (SWITCH, "Enabled"), "SNMP.1.AgentCommunity": ("text", "public"), "Redfish.1.Enable": (SWITCH, "Enabled"),
    "VirtualConsole.1.Enable": (SWITCH, "Enabled"), "Racadm.1.Enable": (SWITCH, "Enabled"),
    "NTPConfigGroup.1.NTPEnable": (SWITCH, "Disabled"), "NTPConfigGroup.1.NTP1": ("text", ""), "NTPConfigGroup.1.NTP2": ("text", ""), "Time.1.Timezone": ("text", "UTC"),
    "IPMILan.1.AlertEnable": (SWITCH, "Disabled"), "EmailAlert.1.Enable": (SWITCH, "Disabled"), "EmailAlert.1.Address": ("text", ""), "RemoteHosts.1.SMTPServerIPAddress": ("text", ""),
    "RemoteHosts.1.SMTPPort": ("port", 25), "SNMPAlert.1.State": (SWITCH, "Disabled"), "SNMPAlert.1.Destination": ("text", ""), "SysLog.1.SysLogEnable": (SWITCH, "Disabled"),
    "SysLog.1.Server1": ("text", ""), "SysLog.1.Port": ("port", 514),
    "Lockdown.1.SystemLockdown": (SWITCH, "Disabled"), "LDAP.1.Enable": (SWITCH, "Disabled"), "ActiveDirectory.1.Enable": (SWITCH, "Disabled"), "Users.1.UserName": ("readonly", ""),
}
state["settings"] = {name: spec[1] for name, spec in SETTINGS.items()}
# Sixteen account places as on a real controller; the first is reserved, the second is the built-in administrator.
state["accounts"] = {str(n): {"name": USER if n == 2 else "", "password": PASSWORD if n == 2 else "", "role": "Administrator" if n == 2 else "None", "enabled": n == 2} for n in range(1, 17)}


def setting_problem(name: str, value):
    """Why a value does not fit a setting, or None."""
    spec = SETTINGS.get(name)
    if spec is None:
        return "The attribute %s is not an attribute of this controller." % name
    kind = spec[0]
    if kind == "readonly":
        return "The attribute %s is read-only and cannot be changed." % name
    if isinstance(kind, list):
        return None if value in kind else "The value %s for the attribute %s is not in the list of acceptable values." % (value, name)
    if kind == "ip":
        parts = str(value).split(".")
        return None if len(parts) == 4 and all(p.isdigit() and int(p) < 256 for p in parts) else "The value %s for the attribute %s is not a valid IPv4 address." % (value, name)
    if kind == "port" or kind.startswith("number"):
        low, high = (1, 65535) if kind == "port" else map(int, kind.split(" ")[1].split("-"))
        return None if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high else "The value %s for the attribute %s is out of range (%d-%d)." % (value, name, low, high)
    return None if isinstance(value, str) and len(value) <= 254 else "The value for the attribute %s is too long." % name


# Installed firmware. The BIOS and the controller keep their previous version, to go back to it.
state["firmware"] = [{"name": name, "version": version, "previous": previous, "key": key} for name, version, previous, key in [
    ("BIOS", BIOS, "2.18.1" if GEN != "16G" else "1.5.8", "bios"), ("Integrated Dell Remote Access Controller", FIRMWARE, "6.10.80.00" if not IDRAC8 else "2.85.85.85", "idrac"),
    ("Lifecycle Controller", FIRMWARE, None, "lc"), (RAID, "51.16.0-5150" if not IDRAC8 else "25.5.9.0001", None, "perc"), ("System CPLD", "1.0.6", None, "cpld"),
    ("Power Supply.Slot.1", "00.1D.7D", None, "psu"), ("Power Supply.Slot.2", "00.1D.7D", None, "psu"),
    ("Broadcom Gigabit Ethernet BCM5720", "22.31.6", None, "network"), ("Backplane 1", "4.35", None, "backplane"), ("Dell OS Driver Pack", "23.03.04", None, "drivers")]]
state["diagnostics"] = None
PNG_SIZE = (320, 200)


def png(kind: str) -> bytes:
    """A small picture of the server's screen: a sign-in screen while it runs, black when off, blue for a crash."""
    import struct
    import zlib
    width, height = PNG_SIZE
    back = {"off": (0, 0, 0), "crash": (0, 80, 200)}.get(kind, (0, 60, 110))
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            box = kind == "on" and 110 <= x < 210 and 85 <= y < 115            # the sign-in box
            lines = kind == "crash" and y in range(60, 140, 16) and 40 <= x < 240
            rows.extend((235, 235, 235) if box or lines else back)
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")


def update_from(filename: str):
    """Which component a Dell update package is for, and its version, read from the file name as Dell names them."""
    lowered = filename.lower()
    key = "bios" if "bios" in lowered else "idrac" if "idrac" in lowered else "perc" if "perc" in lowered or "raid" in lowered else "network" if "network" in lowered or "nic" in lowered else None
    found = __import__("re").search(r"(\d+\.\d+\.\d+(?:\.\d+)?)", filename)
    return key, found.group(1) if found else None


def start_update(filename: str):
    """Queues a firmware update; returns the answer for the controller to give."""
    if not filename.lower().endswith((".exe", ".bin", ".d9", ".d10", ".efi")):
        return error(400, "The file is not a valid Dell Update Package.", "IDRAC.2.9.RED008")
    key, version = update_from(filename)
    part = next((p for p in state["firmware"] if p["key"] == key), None)
    if part is None or not version:
        return error(400, "Unable to apply the update package because it is not applicable to this system.", "IDRAC.2.9.RED006")
    if version == part["version"]:
        return error(400, "The specified firmware version is already installed.", "IDRAC.2.9.RED063")
    jid = job("Firmware Update: " + part["name"], 4)
    state["jobs"][0]["_apply"] = (key, version)
    return Response(status_code=202, headers={"Location": "/redfish/v1/TaskService/Tasks/" + jid})


def apply_pending():
    """What waits for a restart is applied by the restart: BIOS settings and the boot order."""
    if state["bios_pending"]:
        state["bios"].update(state["bios_pending"])
        if "AssetTag" in state["bios_pending"]:
            state["asset_tag"] = str(state["bios_pending"]["AssetTag"])
        state["bios_pending"] = {}
        log("The BIOS settings were changed.", message_id="BIOS001", sel=False)
    if state["boot_order_pending"]:
        state["boot_order"], state["boot_order_pending"] = state["boot_order_pending"], None
        log("The boot order was changed.", message_id="BIOS002", sel=False)
    for j in state["jobs"]:
        if j.get("_on_restart") and j["JobState"] == "Scheduled":
            j.update(JobState="Completed", PercentComplete=100, EndTime=now(), Message="Job completed successfully.", MessageId="PR19")


def now(offset: float = 0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S-00:00", time.gmtime(time.time() + offset))


def log(message: str, severity: str = "OK", message_id: str = "SYS1003", sel: bool = True):
    entry = {"Id": str(state["next_log"]), "Name": "Log Entry " + str(state["next_log"]), "Created": now(), "Message": message, "Severity": severity,
             "MessageId": message_id, "EntryType": "Oem" if not sel else "SEL"}
    state["next_log"] += 1
    state["lc"].insert(0, entry)
    if sel:
        state["sel"].insert(0, dict(entry))


def job(name: str, seconds: float = 4, fail: bool = False) -> str:
    jid = "JID_%012d" % (int(time.time() * 1000) % 10 ** 12)
    state["jobs"].insert(0, {"Id": jid, "Name": name, "JobState": "Scheduled", "PercentComplete": 0, "Message": "Task successfully scheduled.",
                             "MessageId": "SYS001", "StartTime": now(), "EndTime": None, "JobType": name.split(":")[0], "_done": time.time() + seconds, "_fail": fail})
    return jid


def tick():
    """Moves what takes time on a real server: a graceful shutdown, running jobs."""
    if state.get("_off_at") and time.time() >= state["_off_at"]:
        state.pop("_off_at")
        state["power"] = "Off"
        log("The server power is turned off.", message_id="SYS1001")
    if state.get("_on_at") and time.time() >= state["_on_at"]:
        state.pop("_on_at")
        state["power"] = "On"
        log("The server power is turned on.", message_id="SYS1000")
    for j in state["jobs"]:
        if j["JobState"] in ("Scheduled", "Running") and not j.get("_on_restart"):
            left = j["_done"] - time.time()
            if left <= 0:
                j.update(JobState="Failed" if j["_fail"] else "Completed", PercentComplete=100, EndTime=now(),
                         Message="Job failed." if j["_fail"] else "Job completed successfully.", MessageId="RED004" if j["_fail"] else "RED001")
                if j.get("_apply") and not j["_fail"]:          # a finished firmware update: the new version is installed, the old one kept
                    key, version = j.pop("_apply")
                    for part in state["firmware"]:
                        if part["key"] == key:
                            part["previous"], part["version"] = (part["version"] if key in ("bios", "idrac") else None), version
                    log("Firmware update to version %s completed." % version, message_id="SUP1906", sel=False)
                if j.get("_diagnostics"):
                    state["diagnostics"] = j.pop("_diagnostics")
            else:
                j.update(JobState="Running", PercentComplete=max(1, min(99, int(100 - left * 25))), Message="Job in progress.")


def seed():
    for message, severity, mid in [
        ("C: boot completed.", "OK", "SYS1003"), ("OEM software event.", "OK", "SEL1500"), ("Fan 1A is inserted.", "OK", "FAN0001"),
        ("Fan 1A configuration mismatch resolved.", "OK", "HWC2005"), ("The power supplies are redundant.", "OK", "RDU0001"),
        ("The chassis is closed while the power is on.", "OK", "SEC0031"), ("Drive 0 is installed in disk drive bay 1.", "OK", "PDR1016"),
        ("Power supply redundancy is lost.", "Critical", "RDU0012"), ("The input power for power supply 2 is lost.", "Critical", "PSU0003"),
        ("The power input for power supply 2 has been restored.", "OK", "PSU0019"), ("Log cleared.", "OK", "SEL0008")][::-1]:
        log(message, severity, mid)
    log("Successfully logged in using root, from 192.168.0.120 and GUI.", message_id="USR0030", sel=False)
    for index in range(1, 9):
        job("Firmware Update: BIOS" if index % 3 == 0 else "Export: Server Configuration Profile" if index % 3 == 1 else "Configure: RAID.Integrated.1-1", 0, fail=index == 5)
        state["jobs"][0]["Id"] = "JID_%012d" % (700000000000 + index * 4711)
    tick()


def ref(path: str) -> dict:
    return {"@odata.id": path}


def status(health: str = "OK", present: bool = True) -> dict:
    return {"Health": health if present else None, "State": "Enabled" if present else "Absent"}


def collection(path: str, members: dict) -> dict:
    return {"@odata.id": path, "Name": path.rsplit("/", 1)[-1], "Members": [ref(f"{path}/{key}") for key in members], "Members@odata.count": len(members), "_members": members}


def mac(n: int) -> str:
    return "B0:7B:25:%02X:%02X:%02X" % (SERIAL % 256, (SERIAL // 256) % 256, (0x4C + n) % 256)


def resources() -> dict:
    """Every resource of the pretend server, built fresh from the current state."""
    on = state["power"] == "On"
    load = 0.35 + 0.1 * ((int(time.time()) // 7) % 5) / 4
    watts = int((120 + 380 * load) * (SOCKETS / 2)) if on else 14
    systems, chassis, managers = "/redfish/v1/Systems/System.Embedded.1", "/redfish/v1/Chassis/System.Embedded.1", "/redfish/v1/Managers/iDRAC.Embedded.1"
    out = {}
    out["/redfish/v1"] = {"@odata.id": "/redfish/v1", "Id": "RootService", "Name": "Root Service", "RedfishVersion": "1.4.0" if IDRAC8 else "1.17.0",
                          "Product": "Integrated Dell Remote Access Controller", "Vendor": "Dell",
                          "Systems": ref("/redfish/v1/Systems"), "Chassis": ref("/redfish/v1/Chassis"), "Managers": ref("/redfish/v1/Managers"),
                          "UpdateService": ref("/redfish/v1/UpdateService"),
                          "Oem": {"Dell": {"ServiceTag": TAG, "ManagerMACAddress": mac(0), "IsBranded": 0}}}
    out["/redfish/v1/Systems"] = collection("/redfish/v1/Systems", {"System.Embedded.1": None})
    out["/redfish/v1/Chassis"] = collection("/redfish/v1/Chassis", {"System.Embedded.1": None})
    out["/redfish/v1/Managers"] = collection("/redfish/v1/Managers", {"iDRAC.Embedded.1": None})

    system = {"@odata.id": systems, "Id": "System.Embedded.1", "Name": "System", "Manufacturer": "Dell Inc.", "Model": MODEL_NAME, "SKU": TAG,
              "SerialNumber": "CN%d" % (7000000000 + SERIAL * 13), "PartNumber": "0%dA%02d" % (SERIAL % 9000 + 1000, SERIAL % 90), "AssetTag": state["asset_tag"],
              "HostName": "WIN-%s" % TAG if on else "", "PowerState": state["power"], "BiosVersion": state["firmware"][0]["version"], "SystemType": "Physical",
              "UUID": "4c4c4544-0042-%04d-8059-c2c04f%06d" % (SERIAL % 10000, SERIAL % 1000000),
              "Status": {"Health": "OK", "HealthRollup": "OK", "State": "Enabled" if on else "StandbyOffline"},
              "ProcessorSummary": {"Count": SOCKETS, "Model": CPU, "LogicalProcessorCount": SOCKETS * CORES * 2, "Status": status()},
              "MemorySummary": {"TotalSystemMemoryGiB": DIMMS * DIMM_GB, "Status": status()},
              "Boot": {"BootSourceOverrideEnabled": state["boot_enabled"], "BootSourceOverrideTarget": state["boot_target"], "BootSourceOverrideMode": "UEFI",
                       "BootSourceOverrideTarget@Redfish.AllowableValues": ["None", "Pxe", "Cd", "Hdd", "BiosSetup", "Utilities", "UefiTarget", "SDCard", "UefiHttp"]},
              "Actions": {"#ComputerSystem.Reset": {"target": systems + "/Actions/ComputerSystem.Reset", "ResetType@Redfish.AllowableValues": RESET_TYPES}},
              "Processors": ref(systems + "/Processors"), "Memory": ref(systems + "/Memory"), "EthernetInterfaces": ref(systems + "/EthernetInterfaces"),
              "Oem": {"Dell": {"DellSystem": {"CPURollupStatus": "OK", "SysMemPrimaryStatus": "OK", "StorageRollupStatus": "OK", "FanRollupStatus": "OK", "PSRollupStatus": "OK",
                                              "TempRollupStatus": "OK", "VoltRollupStatus": "OK", "BatteryRollupStatus": "OK", "IntrusionRollupStatus": "OK",
                                              "LicensingRollupStatus": "OK", "SystemGeneration": GEN + " Monolithic", "ChassisServiceTag": TAG, "ExpressServiceCode": str(SERIAL * 104729)}}}}
    if IDRAC8:
        system["IndicatorLED"] = "Blinking" if state["led"] else "Off"       # the older way to show the identify light
    else:
        system["LocationIndicatorActive"] = state["led"]
    out[systems] = system
    # Pretend faults (set through /sim/fault): a part that is not healthy, which also makes the whole server unhealthy.
    faults = state.get("faults") or {}
    for part, level in faults.items():
        if part in FAULT_PARTS:
            system["Oem"]["Dell"]["DellSystem"][FAULT_PARTS[part]] = level
    worst = "Critical" if "Critical" in faults.values() else "Warning" if "Warning" in faults.values() else "OK"
    system["Status"].update(Health=worst, HealthRollup=worst)

    cpus ={"CPU.Socket.%d" % n: {"Id": "CPU.Socket.%d" % n, "Name": "CPU %d" % n, "Socket": "CPU.Socket.%d" % n, "Model": CPU, "Manufacturer": "AMD" if "AMD" in CPU else "Intel",
                                  "TotalCores": CORES, "TotalThreads": CORES * 2, "MaxSpeedMHz": 4000, "ProcessorType": "CPU", "Status": status()} for n in range(1, SOCKETS + 1)}
    out[systems + "/Processors"] = collection(systems + "/Processors", cpus)
    slots = ["A%d" % n for n in range(1, DIMMS // 2 + 1)] + ["B%d" % n for n in range(1, DIMMS // 2 + 1)]
    dimms = {"DIMM.Socket." + slot: {"Id": "DIMM.Socket." + slot, "Name": "DIMM " + slot, "DeviceLocator": "DIMM " + slot, "CapacityMiB": DIMM_GB * 1024, "MemoryDeviceType": "DDR5" if GEN == "16G" else "DDR4",
                                     "OperatingSpeedMhz": 4800 if GEN == "16G" else 2933 if GEN != "13G" else 2400, "Manufacturer": "Hynix Semiconductor", "PartNumber": "HMA84GR7CJR4N-XN",
                                     "SerialNumber": "%08X" % (SERIAL * 97 + i * 131071), "Status": status()} for i, slot in enumerate(slots)}
    out[systems + "/Memory"] = collection(systems + "/Memory", dimms)
    nics = {"NIC.Integrated.1-%d-1" % n: {"Id": "NIC.Integrated.1-%d-1" % n, "Name": "System Ethernet Interface", "Description": "Integrated NIC 1 Port %d Partition 1" % n, "MACAddress": mac(n),
                                          "SpeedMbps": 10000 if n < 3 else 0, "LinkStatus": "LinkUp" if n < 3 and on else "LinkDown", "Status": status()} for n in range(1, 5)}
    out[systems + "/EthernetInterfaces"] = collection(systems + "/EthernetInterfaces", nics)

    out[chassis] = {"@odata.id": chassis, "Id": "System.Embedded.1", "Name": "Computer System Chassis", "ChassisType": "RackMount", "Manufacturer": "Dell Inc.", "Model": MODEL_NAME,
                    "SKU": TAG, "SerialNumber": system["SerialNumber"], "PartNumber": system["PartNumber"], "AssetTag": state["asset_tag"], "PowerState": state["power"],
                    "IndicatorLED": "Blinking" if state["led"] else "Lit", "Status": {"Health": "OK", "HealthRollup": "OK", "State": "Enabled"},
                    "Thermal": ref(chassis + "/Thermal"), "Power": ref(chassis + "/Power")}
    inlet = state.get("inlet") or 22 + int(load * 6)
    temps = [("System Board Inlet Temp", inlet, 3, 43, 47), ("System Board Exhaust Temp", inlet + 14 if on else inlet, 3, 75, 80)] + \
            [("CPU%d Temp" % n, 38 + int(load * 40) if on else None, 3, 90, 95) for n in range(1, SOCKETS + 1)]
    out[chassis + "/Thermal"] = {
        "@odata.id": chassis + "/Thermal", "Id": "Thermal", "Name": "Thermal",
        "Fans": [{"MemberId": "0x17||Fan.Embedded.%s" % name, "Name": "System Board Fan" + name, "FanName": "System Board Fan" + name, "Reading": 4800 + int(load * 5000) + i * 40 if on else 0,
                  "ReadingUnits": "RPM", "LowerThresholdCritical": 600, "LowerThresholdNonCritical": 840, "Status": status()} for i, name in enumerate(f"{n}{side}" for n in range(1, 7) for side in "AB")],
        "Temperatures": [{"MemberId": "iDRAC.Embedded.1#" + name.replace(" ", ""), "Name": name, "ReadingCelsius": reading, "LowerThresholdCritical": low, "UpperThresholdNonCritical": warn,
                          "UpperThresholdCritical": high, "Status": status(present=reading is not None)} for name, reading, low, warn, high in temps]}
    out[chassis + "/Power"] = {
        "@odata.id": chassis + "/Power", "Id": "Power", "Name": "Power",
        "PowerControl": [{"MemberId": "PowerControl", "Name": "System Power Control", "PowerConsumedWatts": watts, "PowerCapacityWatts": 1500, "PowerAllocatedWatts": 1100,
                          "PowerLimit": {"LimitInWatts": state["power_cap"], "LimitException": "NoAction" if state["power_cap"] else None},
                          "PowerMetrics": {"AverageConsumedWatts": int(watts * 0.94), "MaxConsumedWatts": int(watts * 1.3), "MinConsumedWatts": int(watts * 0.7), "IntervalInMin": 60}}],
        "PowerSupplies": [{"MemberId": "PSU.Slot.%d" % n, "Name": "PS%d Status" % n, "Model": "PWR SPLY,750W,RDNT,DELTA", "Manufacturer": "DELL", "PowerCapacityWatts": 750, "LineInputVoltage": 230,
                           "PowerInputWatts": watts // 2 + 6, "PowerOutputWatts": watts // 2, "FirmwareVersion": "00.1D.7D", "SerialNumber": "CNDED00%05d" % (SERIAL + n), "Status": status()} for n in (1, 2)],
        "Voltages": [{"MemberId": "iDRAC.Embedded.1#" + name.replace(" ", ""), "Name": name, "ReadingVolts": volts if on or "PS" in name else None, "Status": status(present=on or "PS" in name)}
                     for name, volts in [("PS1 Voltage 1", 230.0), ("PS2 Voltage 2", 230.0), ("System Board 3.3V A PG", 3.3), ("System Board 5V SWITCH PG", 5.0), ("CPU1 VCORE PG", 1.8), ("CPU2 VCORE PG", 1.8)]],
        "Redundancy": [{"MemberId": "SystemBoardPSRedundancy", "Name": "System Board PS Redundancy", "Mode": "N+m", "Status": status()}]}

    out[managers] = {"@odata.id": managers, "Id": "iDRAC.Embedded.1", "Name": "Manager", "ManagerType": "BMC", "Model": GEN + " Monolithic", "FirmwareVersion": state["firmware"][1]["version"],
                     "DateTime": now(), "Status": status(), "EthernetInterfaces": ref(managers + "/EthernetInterfaces"),
                     "Actions": {"#Manager.Reset": {"target": managers + "/Actions/Manager.Reset", "ResetType@Redfish.AllowableValues": ["GracefulRestart"]}}}
    out[managers + "/EthernetInterfaces"] = collection(managers + "/EthernetInterfaces", {"NIC.1": {
        "Id": "NIC.1", "Name": "Manager Ethernet Interface", "MACAddress": mac(0), "HostName": "idrac-" + TAG, "FQDN": "idrac-" + TAG, "SpeedMbps": 1000,
        "IPv4Addresses": [{"Address": state["settings"]["IPv4.1.Address"], "SubnetMask": state["settings"]["IPv4.1.Netmask"], "Gateway": state["settings"]["IPv4.1.Gateway"],
                           "AddressOrigin": "DHCP" if state["settings"]["IPv4.1.DHCPEnable"] == "Enabled" else "Static"}], "Status": status()}})
    attributes = {"ServerOS.1.HostName": system["HostName"], "ServerOS.1.OSName": "Windows Server 2022" if on else "", "ServerOS.1.OSVersion": "10.0" if on else "",
                  "ServerPwr.1.PSRedPolicy": state["ps_policy"], "ServerTopology.1.DataCenterName": "", "ServerTopology.1.RackName": "", "ServerTopology.1.RackSlot": "1"}
    out["/redfish/v1/Managers/System.Embedded.1/Attributes"] = {"@odata.id": "/redfish/v1/Managers/System.Embedded.1/Attributes", "Id": "SystemAttributes", "Attributes": attributes}
    license_entry = {"Id": "FD00000011364489", "Name": LICENSE, "LicenseDescription": [LICENSE], "LicenseType": "Perpetual" if IDRAC8 else "Production", "LicensePrimaryStatus": "OK",
                     "EntitlementID": "FD00000011364489", "LicenseInstallDate": "2023-03-20T09:00:00-00:00", "Status": status()}
    if IDRAC8:
        out["/redfish/v1/Dell/Managers/iDRAC.Embedded.1/DellLicenseCollection"] = collection("/redfish/v1/Dell/Managers/iDRAC.Embedded.1/DellLicenseCollection", {license_entry["Id"]: license_entry})
    else:
        out["/redfish/v1/LicenseService/Licenses"] = collection("/redfish/v1/LicenseService/Licenses", {license_entry["Id"]: license_entry})

    out["/redfish/v1/UpdateService"] = {"@odata.id": "/redfish/v1/UpdateService", "Id": "UpdateService", "ServiceEnabled": True, "FirmwareInventory": ref("/redfish/v1/UpdateService/FirmwareInventory"),
                                        "MultipartHttpPushUri": "/redfish/v1/UpdateService/MultipartUpload",
                                        "Actions": {"#UpdateService.SimpleUpdate": {"target": "/redfish/v1/UpdateService/Actions/UpdateService.SimpleUpdate"}}}
    inventory = {}
    for i, part in enumerate(state["firmware"]):
        for kind, version in (("Installed", part["version"]), ("Previous", part["previous"])):
            if version:
                fid = "%s-%d-%s" % (kind, 100 + i, version)
                inventory[fid] = {"Id": fid, "Name": part["name"], "Version": version, "Updateable": True, "Status": status(),
                                  "Oem": {"Dell": {"DellSoftwareInventory": {"InstallationDate": "2023-03-22T10:1%d:00Z" % (i % 10), "ComponentID": str(100 + i)}}}}
    out["/redfish/v1/UpdateService/FirmwareInventory"] = collection("/redfish/v1/UpdateService/FirmwareInventory", inventory)

    system["Boot"]["BootOrder"] = list(state["boot_order"])
    system["Boot"]["BootOptions"] = ref(systems + "/BootOptions")
    out[systems + "/BootOptions"] = collection(systems + "/BootOptions", {
        bid: {"Id": bid, "Name": bid, "DisplayName": BOOT_NAMES[bid], "BootOptionEnabled": True, "BootOptionReference": bid, "UefiDevicePath": "PciRoot(0x0)/Pci(0x%d,0x0)" % (i + 1)}
        for i, bid in enumerate(state["boot_order"])})
    out[systems + "/Bios"] = {"@odata.id": systems + "/Bios", "Id": "Bios", "Name": "BIOS Configuration Current Settings", "AttributeRegistry": "BiosAttributeRegistry.v1_0_0",
                              "Attributes": dict(state["bios"]), "@Redfish.Settings": {"SettingsObject": ref(systems + "/Bios/Settings"), "SupportedApplyTimes": ["OnReset"]}}
    out[systems + "/Bios/Settings"] = {"@odata.id": systems + "/Bios/Settings", "Id": "Settings", "Name": "BIOS Configuration Pending Settings", "Attributes": dict(state["bios_pending"])}
    out[systems + "/Bios/BiosRegistry"] = {"@odata.id": systems + "/Bios/BiosRegistry", "Id": "BiosAttributeRegistry.v1_0_0", "RegistryEntries": {"Attributes": [
        {"AttributeName": name, "DisplayName": label, "MenuPath": "./" + menu.replace(" ", ""), "Type": kind, "ReadOnly": locked, "HelpText": label + ".", "DisplayOrder": order,
         **({"Value": [{"ValueName": value, "ValueDisplayName": shown} for value, shown in choices]} if choices else {}),
         **({"LowerBound": 60, "UpperBound": 600} if kind == "Integer" else {"MaxLength": 63} if kind == "String" else {})}
        for order, (name, (label, menu, kind, _value, choices, locked)) in enumerate(BIOS_SETTINGS.items())],
        "Menus": [{"MenuName": menu.replace(" ", ""), "DisplayName": menu} for menu in dict.fromkeys(spec[1] for spec in BIOS_SETTINGS.values())]}}
    if not IDRAC8:      # the older controller has no virtual media over Redfish
        media = {key: {"Id": key, "Name": "Virtual " + key, "MediaTypes": m["types"], "Image": m["image"], "ImageName": (m["image"] or "").rsplit("/", 1)[-1] or None, "Inserted": bool(m["image"]),
                       "WriteProtected": True, "ConnectedVia": "URI" if m["image"] else "NotConnected",
                       "Actions": {"#VirtualMedia.InsertMedia": {"target": f"{managers}/VirtualMedia/{key}/Actions/VirtualMedia.InsertMedia"},
                                   "#VirtualMedia.EjectMedia": {"target": f"{managers}/VirtualMedia/{key}/Actions/VirtualMedia.EjectMedia"}}} for key, m in state["media"].items()}
        out[managers + "/VirtualMedia"] = collection(managers + "/VirtualMedia", media)

    out[managers + "/Attributes"] = {"@odata.id": managers + "/Attributes", "Id": "iDRACAttributes", "Name": "OEMAttributeRegistry", "Attributes": dict(state["settings"])}
    out["/redfish/v1/AccountService"] = {"@odata.id": "/redfish/v1/AccountService", "Id": "AccountService", "MinPasswordLength": 8, "Accounts": ref("/redfish/v1/AccountService/Accounts")}
    out["/redfish/v1/AccountService/Accounts"] = collection("/redfish/v1/AccountService/Accounts", {
        number: {"Id": number, "Name": "User Account", "UserName": a["name"], "RoleId": a["role"], "Enabled": a["enabled"], "Password": None, "Locked": False} for number, a in state["accounts"].items()})

    storage = systems + "/Storage"
    used = {d: vid for vid, v in state["volumes"].items() for d in v["drives"]}
    drives = {}
    for did, d in state["drives"].items():
        raid_state = "Online" if did in used else "Spare" if d["spare"] else "Ready"
        drives[did] = {"Id": did, "Name": "%s 0:1:%d" % ("Solid State Disk" if d["media"] == "SSD" else "Physical Disk", d["bay"]), "CapacityBytes": d["bytes"], "MediaType": d["media"],
                       "Protocol": d["protocol"], "Manufacturer": "SAMSUNG" if d["media"] == "SSD" else "SEAGATE", "Model": "MZ7LH480HBHQ0D3" if d["media"] == "SSD" else "ST1800MM0129",
                       "SerialNumber": "S%07X" % (SERIAL * 31 + d["bay"] * 65537), "Revision": "HG58" if d["media"] == "SSD" else "C0A2", "FailurePredicted": False,
                       "HotspareType": "Global" if d["spare"] else "None", "PredictedMediaLifeLeftPercent": 97 if d["media"] == "SSD" else None, "Status": status(),
                       "PhysicalLocation": {"PartLocation": {"LocationOrdinalValue": d["bay"], "LocationType": "Slot"}},
                       "Links": {"Volumes": [ref(f"{storage}/{CONTROLLER}/Volumes/{used[did]}")] if did in used else []},
                       "Oem": {"Dell": {"DellPhysicalDisk": {"RaidStatus": raid_state, "Slot": d["bay"]}}}}
        if not IDRAC8:
            drives[did]["LocationIndicatorActive"] = d["blink"]
    volumes = {vid: {"Id": vid, "Name": v["name"], "CapacityBytes": v["bytes"], "RAIDType": v["level"], "VolumeType": {"RAID0": "NonRedundant", "RAID1": "Mirrored", "RAID5": "StripedWithParity",
                                                                                                                      "RAID6": "StripedWithParity", "RAID10": "SpannedMirrors"}[v["level"]],
                     "Status": status(), "Encrypted": False, "Links": {"Drives": [ref(f"{storage}/{CONTROLLER}/Drives/{d}") for d in v["drives"]]},
                     "Operations": [{"OperationName": "Background Initialization", "PercentageComplete": 40}] if v.get("_init_until", 0) > time.time() else [],
                     "Oem": {"Dell": {"DellVirtualDisk": {"StripeSize": "64KB", "ReadCachePolicy": "ReadAhead", "WriteCachePolicy": "WriteBack", "RaidStatus": "Online"}}}}
               for vid, v in state["volumes"].items()}
    controller = {"Id": CONTROLLER, "Name": RAID, "Description": "Integrated RAID Controller 1", "Status": {"Health": "OK", "HealthRollup": "OK", "State": "Enabled"},
                  "StorageControllers": [{"MemberId": CONTROLLER, "Name": RAID, "Model": RAID, "Manufacturer": "DELL", "FirmwareVersion": "25.5.9.0001" if IDRAC8 else "51.16.0-5150",
                                          "SpeedGbps": 12, "SupportedDeviceProtocols": ["SAS", "SATA"], "SupportedRAIDTypes": RAID_LEVELS, "Status": status()}],
                  "Drives": [ref(f"{storage}/{CONTROLLER}/Drives/{d}") for d in drives], "Volumes": ref(f"{storage}/{CONTROLLER}/Volumes")}
    out[storage] = collection(storage, {CONTROLLER: controller})
    out[f"{storage}/{CONTROLLER}/Drives"] = collection(f"{storage}/{CONTROLLER}/Drives", drives)
    out[f"{storage}/{CONTROLLER}/Volumes"] = collection(f"{storage}/{CONTROLLER}/Volumes", volumes)

    sel = {e["Id"]: e for e in state["sel"]}
    lc = {e["Id"]: e for e in state["lc"]}
    if IDRAC8:      # the older controller keeps its logs under shorter addresses
        out[managers + "/Logs/Sel"] = collection(managers + "/Logs/Sel", sel)
        out[managers + "/Logs/Lclog"] = collection(managers + "/Logs/Lclog", lc)
    else:
        out[managers + "/LogServices/Sel/Entries"] = collection(managers + "/LogServices/Sel/Entries", sel)
        out[managers + "/LogServices/Lclog/Entries"] = collection(managers + "/LogServices/Lclog/Entries", lc)
    out[managers + "/Jobs"] = collection(managers + "/Jobs", {j["Id"]: {k: v for k, v in j.items() if not k.startswith("_")} for j in state["jobs"]})
    return out


def error(code: int, message: str, message_id: str = "IDRAC.2.9.SYS403") -> JSONResponse:
    return JSONResponse({"error": {"code": "Base.1.12.GeneralError", "message": "A general error has occurred. See ExtendedInfo for more information",
                                   "@Message.ExtendedInfo": [{"Message": message, "MessageId": message_id, "Severity": "Critical", "Resolution": "Check the request and try again."}]}}, code)


def empty() -> Response:
    return Response(status_code=204)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def sign_in(request: Request, call_next):
    path = request.url.path.rstrip("/")
    if path not in ("/redfish/v1", "/redfish"):          # the service root answers without a sign-in, as on a real controller
        given = request.headers.get("authorization", "")
        try:
            user, _, password = base64.b64decode(given.split(" ", 1)[1]).decode().partition(":")
        except Exception:
            user = password = ""
        account = next((a for a in state["accounts"].values() if a["name"] and a["name"] == user), None)
        if not (account and account["enabled"] and account["role"] != "None" and password and hmac.compare_digest(password, account["password"])):
            message = "Unable to complete the operation because an invalid username and/or password is entered, and therefore authentication failed."
            return JSONResponse({"error": {"code": "Base.1.12.GeneralError", "message": message,
                                           "@Message.ExtendedInfo": [{"Message": message, "MessageId": "IDRAC.2.9.SEC0006", "Severity": "Critical"}]}}, 401,
                                {"WWW-Authenticate": 'Basic realm="RedfishService"'})
    return await call_next(request)


SYSTEM = "/redfish/v1/Systems/System.Embedded.1"
MANAGER = "/redfish/v1/Managers/iDRAC.Embedded.1"


@app.post(SYSTEM + "/Actions/ComputerSystem.Reset")
async def reset(request: Request):
    wanted = (await request.json()).get("ResetType")
    with lock:
        tick()
        on = state["power"] == "On"
        if wanted not in RESET_TYPES:
            return error(400, "The value %s for the property ResetType is not in the list of acceptable values." % wanted, "Base.1.12.PropertyValueNotInList")
        if wanted == "PushPowerButton":
            wanted = "GracefulShutdown" if on else "On"
        if wanted == "On" and on:
            return error(409, "Server is already powered ON.", "IDRAC.2.9.PSU501")
        if wanted in ("ForceOff", "GracefulShutdown") and not on:
            return error(409, "Server is already powered OFF.", "IDRAC.2.9.PSU502")
        if wanted in ("ForceRestart", "GracefulRestart", "PowerCycle", "Nmi") and not on:
            return error(409, "The server is turned off, so this operation cannot be done.", "IDRAC.2.9.PSU507")
        state.pop("_off_at", None)
        state.pop("_on_at", None)
        if wanted == "On":
            state["power"] = "On"
            log("The server power is turned on.", message_id="SYS1000")
        elif wanted == "ForceOff":
            state["power"] = "Off"
            log("The server power is turned off.", message_id="SYS1001")
        elif wanted == "GracefulShutdown":
            state["_off_at"] = time.time() + 5          # the operating system needs a moment to shut down
            log("A graceful shutdown of the operating system was requested.", message_id="SYS1002", sel=False)
        elif wanted == "Nmi":
            log("A non-maskable interrupt was sent to the operating system.", "Warning", "SYS1006")
        else:
            if wanted == "PowerCycle":
                state["power"] = "Off"
                state["_on_at"] = time.time() + 3
            log("The server was restarted (%s)." % wanted, message_id="SYS1003")
        if wanted in ("On", "ForceRestart", "GracefulRestart", "PowerCycle"):
            apply_pending()
            if state["boot_enabled"] == "Once":
                state.update(boot_enabled="Disabled", boot_target="None")      # a one-time boot choice is used up by the next start
    return empty()


@app.patch(SYSTEM)
@app.patch("/redfish/v1/Chassis/System.Embedded.1")
async def change(request: Request):
    body = await request.json()
    with lock:
        if "LocationIndicatorActive" in body:
            if IDRAC8:
                return error(400, "The property LocationIndicatorActive is not in the list of valid properties for the resource.", "Base.1.0.PropertyUnknown")
            state["led"] = bool(body["LocationIndicatorActive"])
        if "IndicatorLED" in body:
            if body["IndicatorLED"] not in ("Blinking", "Lit", "Off"):
                return error(400, "The value %s for the property IndicatorLED is not in the list of acceptable values." % body["IndicatorLED"], "Base.1.12.PropertyValueNotInList")
            state["led"] = body["IndicatorLED"] == "Blinking"
        if "AssetTag" in body:
            state["asset_tag"] = state["bios"]["AssetTag"] = str(body["AssetTag"])[:63]
        boot = body.get("Boot") or {}
        if "BootOrder" in boot:
            if IDRAC8:
                return error(400, "The property BootOrder is a read only property and cannot be assigned a value.", "Base.1.0.PropertyNotWritable")
            if sorted(boot["BootOrder"]) != sorted(state["boot_order"]):
                return error(400, "The boot order must list every boot option exactly once.", "IDRAC.2.9.SYS426")
            state["boot_order_pending"] = list(boot["BootOrder"])
            job("Configure: BIOS.Setup.1-1")
            state["jobs"][0]["_on_restart"] = True
        if "BootSourceOverrideTarget" in boot or "BootSourceOverrideEnabled" in boot:
            target = boot.get("BootSourceOverrideTarget", state["boot_target"])
            if target not in ("None", "Pxe", "Cd", "Hdd", "BiosSetup", "Utilities", "UefiTarget", "SDCard", "UefiHttp"):
                return error(400, "The value %s for the property BootSourceOverrideTarget is not in the list of acceptable values." % target, "Base.1.12.PropertyValueNotInList")
            state["boot_target"] = target
            state["boot_enabled"] = boot.get("BootSourceOverrideEnabled", "Once") if target != "None" else "Disabled"
        if "LocationIndicatorActive" in body or "IndicatorLED" in body:
            log("The identify light was turned %s." % ("on" if state["led"] else "off"), message_id="SYS1010", sel=False)
    return JSONResponse({"Success": {"Message": "Successfully Completed Request"}}, 200) if IDRAC8 else empty()


@app.post(MANAGER + "/LogServices/Sel/Actions/LogService.ClearLog")
@app.post(MANAGER + "/Actions/Oem/DellManager.ClearSel")
async def clear_sel():
    with lock:
        state["sel"].clear()
        log("Log cleared.", message_id="SEL0008")
    return empty()


@app.delete(MANAGER + "/Jobs/{job_id}")
async def delete_job(job_id: str):
    with lock:
        tick()
        found = next((j for j in state["jobs"] if j["Id"] == job_id), None)
        if found is None:
            return error(404, "Invalid Job ID.", "IDRAC.2.9.SUP011")
        if found["JobState"] == "Running":
            return error(409, "The job cannot be deleted while it is running.", "IDRAC.2.9.JCP013")
        state["jobs"].remove(found)
    return JSONResponse({"@Message.ExtendedInfo": [{"Message": "The specified job was deleted", "MessageId": "IDRAC.2.9.SUP020"}]}, 200)


@app.patch(SYSTEM + "/Bios/Settings")
async def change_bios(request: Request):
    if IDRAC8:
        return read_only()
    wanted = (await request.json()).get("Attributes") or {}
    with lock:
        for name, value in wanted.items():
            spec = BIOS_SETTINGS.get(name)
            if spec is None:
                return error(400, "The attribute %s is not a BIOS attribute of this server." % name, "Base.1.12.PropertyUnknown")
            if spec[5]:
                return error(400, "The attribute %s is read-only and cannot be changed." % name, "Base.1.12.PropertyNotWritable")
            if spec[2] == "Enumeration" and value not in [choice for choice, _shown in spec[4]]:
                return error(400, "The value %s for the attribute %s is not in the list of acceptable values." % (value, name), "Base.1.12.PropertyValueNotInList")
            if spec[2] == "Integer" and not (isinstance(value, int) and 60 <= value <= 600):
                return error(400, "The value %s for the attribute %s is out of range." % (value, name), "Base.1.12.PropertyValueOutOfRange")
            if spec[2] == "String" and (not isinstance(value, str) or len(value) > 63):
                return error(400, "The value for the attribute %s is too long." % name, "Base.1.12.PropertyValueFormatError")
        if not wanted:
            return error(400, "No attribute was given.", "Base.1.12.MalformedJSON")
        state["bios_pending"].update(wanted)
        if not any(j.get("_on_restart") and j["JobState"] == "Scheduled" for j in state["jobs"]):
            job("Configure: BIOS.Setup.1-1")
            state["jobs"][0]["_on_restart"] = True
        return Response(status_code=202, headers={"Location": MANAGER + "/Jobs/" + state["jobs"][0]["Id"]})


@app.post(SYSTEM + "/Bios/Settings/Actions/Oem/DellManager.ClearPending")
async def clear_pending():
    with lock:
        state["bios_pending"] = {}
        state["boot_order_pending"] = None
        state["jobs"] = [j for j in state["jobs"] if not (j.get("_on_restart") and j["JobState"] == "Scheduled")]
    return JSONResponse({"@Message.ExtendedInfo": [{"Message": "Successfully Completed Request", "MessageId": "Base.1.12.Success"}]})


@app.patch("/redfish/v1/Chassis/System.Embedded.1/Power")
async def change_power(request: Request):
    controls = (await request.json()).get("PowerControl") or [{}]
    limit = (controls[0].get("PowerLimit") or {}).get("LimitInWatts", "missing")
    with lock:
        if limit == "missing" or not (limit is None or (isinstance(limit, int) and 200 <= limit <= 1500)):
            return error(400, "The power cap must be between 200 and 1500 watts for this server.", "IDRAC.2.9.PWR8557")
        if limit is not None and "Datacenter" not in LICENSE and "Enterprise" not in LICENSE:
            return error(403, "The required license is missing or expired.", "IDRAC.2.9.LIC501")
        state["power_cap"] = limit
    return JSONResponse({"@Message.ExtendedInfo": [{"Message": "Successfully Completed Request", "MessageId": "Base.1.12.Success"}]})


@app.patch("/redfish/v1/Managers/System.Embedded.1/Attributes")
async def change_attributes(request: Request):
    wanted = (await request.json()).get("Attributes") or {}
    with lock:
        for name, value in wanted.items():
            if name != "ServerPwr.1.PSRedPolicy":
                return error(400, "The attribute %s cannot be changed here." % name, "Base.1.12.PropertyNotWritable")
            if value not in PS_POLICIES:
                return error(400, "The value %s for the attribute %s is not in the list of acceptable values." % (value, name), "Base.1.12.PropertyValueNotInList")
            state["ps_policy"] = value
    return JSONResponse({"@Message.ExtendedInfo": [{"Message": "Successfully Completed Request", "MessageId": "Base.1.12.Success"}]})


@app.post(MANAGER + "/VirtualMedia/{device}/Actions/VirtualMedia.{action}")
async def virtual_media(device: str, action: str, request: Request):
    if IDRAC8 or device not in state["media"]:
        return error(404, "Unable to complete the operation because the resource entered is not found.", "IDRAC.2.9.SYS403")
    body = await request.json() if action == "InsertMedia" else {}
    with lock:
        slot = state["media"][device]
        if action == "InsertMedia":
            image = str(body.get("Image") or "")
            if slot["image"]:
                return error(500, "The Virtual Media image server is already connected.", "IDRAC.2.9.VRM0012")
            if not image.lower().startswith(("http://", "https://", "nfs://", "//")) or not image.lower().endswith((".iso", ".img")):
                return error(400, "Unable to locate the ISO or IMG image file or folder in the network share location because the file or folder path or the user credentials entered are incorrect.", "IDRAC.2.9.RAC0720")
            slot["image"] = image
            log("Virtual media image %s was connected." % image.rsplit("/", 1)[-1], message_id="VME0001", sel=False)
        elif action == "EjectMedia":
            if not slot["image"]:
                return error(500, "No Virtual Media devices are currently connected.", "IDRAC.2.9.VRM0009")
            slot["image"] = None
        else:
            return error(404, "The action is not supported by the resource.", "Base.1.12.ActionNotSupported")
    return empty()


PROFILE = MANAGER + "/Actions/Oem/EID_674_Manager."


def profile_document() -> dict:
    return {"SystemConfiguration": {"Model": MODEL_NAME, "ServiceTag": TAG, "TimeStamp": time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime()), "Components": [
        {"FQDD": "BIOS.Setup.1-1", "Attributes": [{"Name": name, "Value": str(value), "Set On Import": "False" if BIOS_SETTINGS[name][5] else "True", "Comment": "Read-Only" if BIOS_SETTINGS[name][5] else "Read and Write"}
                                                 for name, value in state["bios"].items()]},
        {"FQDD": "System.Embedded.1", "Attributes": [{"Name": "ServerPwr.1#PSRedPolicy", "Value": state["ps_policy"], "Set On Import": "True", "Comment": "Read and Write"}]}]}}


@app.post(PROFILE + "ExportSystemConfiguration")
async def export_profile(request: Request):
    body = await request.json()
    if IDRAC8:
        return read_only()
    if body.get("ExportFormat") not in ("JSON", "XML"):
        return error(400, "The value for the property ExportFormat is not in the list of acceptable values.", "Base.1.12.PropertyValueNotInList")
    with lock:
        jid = job("Export: Server Configuration Profile", 2)
        state["exports"][jid] = profile_document()
    return Response(status_code=202, headers={"Location": "/redfish/v1/TaskService/Tasks/" + jid})


@app.post(PROFILE + "ImportSystemConfiguration")
async def import_profile(request: Request):
    body = await request.json()
    if IDRAC8:
        return read_only()
    try:
        document = json.loads(body.get("ImportBuffer") or "")["SystemConfiguration"]
        components = {c["FQDD"]: {a["Name"]: a["Value"] for a in c["Attributes"] if a.get("Set On Import", "True") == "True"} for c in document["Components"]}
    except (ValueError, KeyError, TypeError):
        return error(400, "Unable to import the Server Configuration Profile because the file is not a valid profile.", "IDRAC.2.9.SYS051")
    with lock:
        bad = [name for name in components.get("BIOS.Setup.1-1", {}) if name not in BIOS_SETTINGS]
        jid = job("Import: Server Configuration Profile", 3, fail=bool(bad))
        if not bad:
            for name, value in components.get("BIOS.Setup.1-1", {}).items():
                kind, choices = BIOS_SETTINGS[name][2], BIOS_SETTINGS[name][4]
                if kind == "Enumeration" and value not in [c for c, _s in choices]:
                    continue
                state["bios"][name] = int(value) if kind == "Integer" and str(value).isdigit() else value
            state["asset_tag"] = str(state["bios"].get("AssetTag") or "")
            policy = components.get("System.Embedded.1", {}).get("ServerPwr.1#PSRedPolicy")
            if policy in PS_POLICIES:
                state["ps_policy"] = policy
            log("A Server Configuration Profile was imported.", message_id="SYS053", sel=False)
    return Response(status_code=202, headers={"Location": "/redfish/v1/TaskService/Tasks/" + jid})


@app.get("/redfish/v1/TaskService/Tasks/{jid}")
async def task(jid: str):
    with lock:
        tick()
        found = next((j for j in state["jobs"] if j["Id"] == jid), None)
        if found is None:
            return error(404, "Invalid Job ID.", "IDRAC.2.9.SUP011")
        if found["JobState"] in ("Scheduled", "Running"):
            return JSONResponse({"@odata.id": "/redfish/v1/TaskService/Tasks/" + jid, "Id": jid, "TaskState": "Running", "PercentComplete": found["PercentComplete"]}, 202)
        if jid in state["exports"] and found["JobState"] == "Completed":
            return JSONResponse(state["exports"][jid])       # a finished export answers with the profile itself
        return JSONResponse({"@odata.id": "/redfish/v1/TaskService/Tasks/" + jid, "Id": jid, "TaskState": "Completed" if found["JobState"] == "Completed" else "Exception",
                             "TaskStatus": "OK" if found["JobState"] == "Completed" else "Critical", "Messages": [{"Message": found["Message"], "MessageId": found["MessageId"]}]})


@app.post("/redfish/v1/UpdateService/Actions/UpdateService.SimpleUpdate")
async def simple_update(request: Request):
    image = str((await request.json()).get("ImageURI") or "")
    with lock:
        tick()
        if image.startswith("/redfish/v1/UpdateService/FirmwareInventory/Previous-"):      # going back to the version before
            number = image.rsplit("/", 1)[-1].split("-")[1]
            part = state["firmware"][int(number) - 100] if number.isdigit() and 0 <= int(number) - 100 < len(state["firmware"]) else None
            if part is None or not part["previous"]:
                return error(400, "There is no previous version of this firmware to go back to.", "IDRAC.2.9.RED007")
            jid = job("Firmware Rollback: " + part["name"], 4)
            state["jobs"][0]["_apply"] = (part["key"], part["previous"])
            return Response(status_code=202, headers={"Location": "/redfish/v1/TaskService/Tasks/" + jid})
        if IDRAC8:
            return read_only()
        if not image.lower().startswith(("http://", "https://", "nfs://")):
            return error(400, "Unable to transfer the firmware image because the address is not reachable or not supported.", "IDRAC.2.9.RED009")
        return start_update(image.rsplit("/", 1)[-1])


@app.post("/redfish/v1/UpdateService/MultipartUpload")
async def multipart_upload(request: Request):
    body = await request.body()
    if IDRAC8:
        return read_only()
    found = __import__("re").search(rb'name="UpdateFile";\s*filename="([^"]+)"', body)
    with lock:
        tick()
        if found is None or b'name="UpdateParameters"' not in body:
            return error(400, "The request body is not a valid firmware upload.", "Base.1.12.MalformedJSON")
        return start_update(found.group(1).decode(errors="replace"))


@app.post(MANAGER + "/Actions/Manager.Reset")
async def restart_controller(request: Request):
    kind = (await request.json()).get("ResetType")
    if kind != "GracefulRestart":
        return error(400, "The value %s for the property ResetType is not in the list of acceptable values." % kind, "Base.1.12.PropertyValueNotInList")
    with lock:
        log("The controller was restarted.", message_id="RAC0182", sel=False)
    return empty()


@app.patch(MANAGER + "/Attributes")
async def change_settings(request: Request):
    wanted = (await request.json()).get("Attributes") or {}
    with lock:
        if not wanted:
            return error(400, "No attribute was given.", "Base.1.12.MalformedJSON")
        if state["settings"]["Lockdown.1.SystemLockdown"] == "Enabled" and list(wanted) != ["Lockdown.1.SystemLockdown"]:
            return error(403, "Unable to complete the operation because the system lockdown mode is enabled.", "IDRAC.2.9.LC079")
        for name, value in wanted.items():
            problem = setting_problem(name, value)
            if problem:
                return error(400, problem, "Base.1.12.PropertyValueNotInList")
        state["settings"].update(wanted)
        log("The controller's settings were changed: %s." % ", ".join(wanted), message_id="RAC1041", sel=False)
    return JSONResponse({"@Message.ExtendedInfo": [{"Message": "Successfully Completed Request", "MessageId": "Base.1.12.Success"}]})


@app.patch("/redfish/v1/AccountService/Accounts/{number}")
async def change_account(number: str, request: Request):
    body = await request.json()
    with lock:
        account = state["accounts"].get(number)
        if account is None:
            return error(404, "Unable to complete the operation because the account does not exist.", "IDRAC.2.9.SYS403")
        if number == "1":
            return error(400, "The first account is reserved and cannot be changed.", "IDRAC.2.9.RAC0288")
        name = body.get("UserName", account["name"])
        if "UserName" in body and name and any(a["name"] == name for n, a in state["accounts"].items() if n != number):
            return error(400, "The user name is already in use by another account.", "IDRAC.2.9.RAC0212")
        if "UserName" in body and name and not __import__("re").match(r"^[A-Za-z0-9._@-]{1,16}$", name):
            return error(400, "The user name has characters that are not allowed, or is longer than 16 characters.", "IDRAC.2.9.RAC0213")
        if "Password" in body and body["Password"] is not None and len(str(body["Password"])) < 8:
            return error(400, "The password does not meet the requirement of at least 8 characters.", "IDRAC.2.9.RAC0298")
        if "RoleId" in body and body["RoleId"] not in ("Administrator", "Operator", "ReadOnly", "None"):
            return error(400, "The value for the property RoleId is not in the list of acceptable values.", "Base.1.12.PropertyValueNotInList")
        if body.get("Enabled") and not (name and (body.get("Password") or account["password"])):
            return error(400, "An account needs a user name and a password before it can be enabled.", "IDRAC.2.9.RAC0289")
        account["name"] = name
        if body.get("Password"):
            account["password"] = str(body["Password"])
        account["role"] = body.get("RoleId", account["role"])
        account["enabled"] = bool(body.get("Enabled", account["enabled"]))
        if not name:
            account.update(password="", role="None", enabled=False)
        log("The account in place %s was changed." % number, message_id="USR0034", sel=False)
    return JSONResponse({"@Message.ExtendedInfo": [{"Message": "Successfully Completed Request", "MessageId": "Base.1.12.Success"}]})


FAULT_PARTS = {"Processors": "CPURollupStatus", "Memory": "SysMemPrimaryStatus", "Storage": "StorageRollupStatus", "Fans": "FanRollupStatus", "Power supplies": "PSRollupStatus",
               "Temperatures": "TempRollupStatus", "Voltages": "VoltRollupStatus", "Batteries": "BatteryRollupStatus", "Intrusion": "IntrusionRollupStatus"}


@app.get("/sim/fault")
async def pretended_faults():
    """Not part of a real controller: says that this is a simulator and which faults it pretends now."""
    with lock:
        return JSONResponse({"simulator": True, "parts": list(FAULT_PARTS), "faults": state.get("faults") or {}, "inlet": state.get("inlet")})


@app.post("/sim/fault")
async def pretend_fault(request: Request):
    """Not part of a real controller: makes the simulated server report a fault, to try alerts and the health pages.
    {"part": "Fans", "health": "Critical"} sets a part to OK, Warning or Critical; {"inlet": 41} fixes the inlet temperature (null: back to normal)."""
    body = await request.json()
    with lock:
        if "part" in body:
            if body["part"] not in FAULT_PARTS or body.get("health") not in ("OK", "Warning", "Critical"):
                return error(400, "Give a part (%s) and a health of OK, Warning or Critical." % ", ".join(FAULT_PARTS), "Base.1.12.PropertyValueNotInList")
            faults = state.setdefault("faults", {})
            if body["health"] == "OK":
                faults.pop(body["part"], None)
            else:
                faults[body["part"]] = body["health"]
                log("%s: a %s condition was detected." % (body["part"], body["health"].lower()), body["health"], "SIM0001")
        if "inlet" in body:
            state["inlet"] = body["inlet"] if isinstance(body["inlet"], (int, float)) else None
        return JSONResponse({"faults": state.get("faults") or {}, "inlet": state.get("inlet")})


LC_SERVICE = MANAGER + "/Oem/Dell/DellLCService/Actions/DellLCService."


@app.post(LC_SERVICE + "{action}")
async def lifecycle_service(action: str, request: Request):
    body = await request.json()
    if IDRAC8:
        return error(404, "Unable to complete the operation because the resource entered is not found.", "IDRAC.2.9.SYS403")
    with lock:
        tick()
        if action == "ExportServerScreenShot":
            kind = body.get("FileType")
            if kind not in ("ServerScreenShot", "LastCrashScreenShot", "Preboot"):
                return error(400, "The value for the property FileType is not in the list of acceptable values.", "Base.1.12.PropertyValueNotInList")
            picture = png("crash" if kind == "LastCrashScreenShot" else "on" if state["power"] == "On" else "off")
            return JSONResponse({"ServerScreenShotFile": base64.b64encode(picture).decode(), "@Message.ExtendedInfo": [{"Message": "Successfully Completed Request", "MessageId": "Base.1.12.Success"}]})
        if action == "SupportAssistCollection":
            jid = job("SupportAssist Collection", 3)
            return Response(status_code=202, headers={"Location": "/redfish/v1/TaskService/Tasks/" + jid})
        if action == "RunePSADiagnostics":
            if any(j["Name"].startswith("Remote Diagnostics") and j["JobState"] in ("Scheduled", "Running") for j in state["jobs"]):
                return error(409, "A diagnostics job is already running.", "IDRAC.2.9.SYS098")
            mode = body.get("RunMode", "Express")
            jid = job("Remote Diagnostics (%s)" % mode, 4)
            state["jobs"][0]["_diagnostics"] = "\n".join(["Dell Diagnostics (%s)" % mode, "Service Tag: " + TAG, "Finished: " + now(), "", "** Processor - Stress Test ** Pass", "** Memory - MemBIST ** Pass",
                                                         "** Hard Drive - SMART ** Pass", "** Fan - Speed Test ** Pass", "** Power Supply - Status ** Pass", "", "Result: PASS, no errors found."])
            log("Remote diagnostics were started; the server restarts to run them.", message_id="SYS096", sel=False)
            return Response(status_code=202, headers={"Location": "/redfish/v1/TaskService/Tasks/" + jid})
        if action == "ExportePSADiagnosticsResult":
            if state["diagnostics"] is None:
                return error(400, "Unable to export the diagnostics results because the results do not exist.", "IDRAC.2.9.SYS099")
            return Response(status_code=202, headers={"Location": "/redfish/v1/Dell/diags.txt"})
    return error(404, "The action %s is not supported by the resource." % action, "Base.1.12.ActionNotSupported")


@app.get("/redfish/v1/Dell/diags.txt")
async def diagnostics_file():
    return Response(state["diagnostics"] or "", media_type="text/plain")


@app.get("/redfish/v1/Dell/sacollect.zip")
async def support_file():
    import io
    import zipfile
    buffer = io.BytesIO()
    with lock, zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("tsr/sysinfo/inventory.txt", "Model: %s\nService Tag: %s\nBIOS: %s\niDRAC: %s\n" % (MODEL_NAME, TAG, state["firmware"][0]["version"], state["firmware"][1]["version"]))
        archive.writestr("tsr/logs/lclog.txt", "\n".join("%s %s %s" % (e["Created"], e["MessageId"], e["Message"]) for e in state["lc"]))
        archive.writestr("tsr/README.txt", "Simulated technical support report.\n")
    return Response(buffer.getvalue(), media_type="application/zip")


STORAGE = SYSTEM + "/Storage/" + CONTROLLER
RAID_SERVICE = SYSTEM + "/Oem/Dell/DellRaidService/Actions/DellRaidService."


def accepted(name: str) -> Response:
    """A storage change is taken as a job; its address comes back in the Location header, as on a real controller."""
    jid = job("Configure: " + CONTROLLER, 3)
    return Response(status_code=202, headers={"Location": "/redfish/v1/TaskService/Tasks/" + jid})


def read_only() -> JSONResponse:
    return error(405, "Method not allowed for this resource on this firmware version.", "Base.1.0.ActionNotSupported")


@app.post(STORAGE + "/Volumes")
async def create_volume(request: Request):
    if IDRAC8:
        return read_only()
    body = await request.json()
    level = body.get("RAIDType") or {"NonRedundant": "RAID0", "Mirrored": "RAID1", "StripedWithParity": "RAID5", "SpannedMirrors": "RAID10"}.get(body.get("VolumeType"))
    picked = [str(d.get("@odata.id", "")).rsplit("/", 1)[-1] for d in body.get("Drives") or []]
    with lock:
        tick()
        used = {d for v in state["volumes"].values() for d in v["drives"]}
        if level not in RAID_LEVELS:
            return error(400, "The RAID level %s is not supported by the controller." % level, "IDRAC.2.9.STOR025")
        if not picked or any(d not in state["drives"] for d in picked) or len(set(picked)) != len(picked):
            return error(400, "Unable to complete the operation because one or more physical disks do not exist.", "IDRAC.2.9.STOR026")
        if any(d in used or state["drives"][d]["spare"] for d in picked):
            return error(400, "Unable to create the virtual disk because a physical disk is not in the Ready state.", "IDRAC.2.9.STOR028")
        if len({state["drives"][d]["media"] for d in picked}) > 1:
            return error(400, "Unable to create the virtual disk because HDD and SSD cannot be mixed in a virtual disk.", "IDRAC.2.9.STOR030")
        room = usable_bytes(level, [state["drives"][d]["bytes"] for d in picked])
        if not room:
            return error(400, "The number of physical disks selected does not match the selected RAID level.", "IDRAC.2.9.STOR029")
        wanted = int(body.get("CapacityBytes") or room)
        if not 0 < wanted <= room:
            return error(400, "The requested size is larger than the room the selected physical disks give.", "IDRAC.2.9.STOR031")
        number = next(n for n in range(64) if "Disk.Virtual.%d:%s" % (n, CONTROLLER) not in state["volumes"])
        state["volumes"]["Disk.Virtual.%d:%s" % (number, CONTROLLER)] = {"name": str(body.get("Name") or "Virtual Disk %d" % number)[:15], "level": level, "drives": picked, "bytes": wanted,
                                                                         "_init_until": time.time() + 8}
        log("A virtual disk was created on %s." % CONTROLLER, message_id="VDR1", sel=False)
        return accepted("create")


@app.delete(STORAGE + "/Volumes/{volume}")
async def delete_volume(volume: str):
    if IDRAC8:
        return read_only()
    with lock:
        tick()
        if state["volumes"].pop(volume, None) is None:
            return error(404, "Unable to complete the operation because the virtual disk does not exist.", "IDRAC.2.9.STOR027")
        log("Virtual disk %s was deleted." % volume, "Warning", "VDR3", sel=False)
        return accepted("delete")


@app.post(STORAGE + "/Volumes/{volume}/Actions/Volume.Initialize")
async def initialize_volume(volume: str, request: Request):
    if IDRAC8:
        return read_only()
    kind = (await request.json()).get("InitializeType", "Fast")
    with lock:
        if volume not in state["volumes"]:
            return error(404, "Unable to complete the operation because the virtual disk does not exist.", "IDRAC.2.9.STOR027")
        if kind not in ("Fast", "Slow"):
            return error(400, "The value %s for the property InitializeType is not in the list of acceptable values." % kind, "Base.1.12.PropertyValueNotInList")
        state["volumes"][volume]["_init_until"] = time.time() + (6 if kind == "Fast" else 20)
        return accepted("initialize")


@app.post(RAID_SERVICE + "{action}")
async def raid_service(action: str, request: Request):
    if IDRAC8:
        return read_only()
    target = (await request.json()).get("TargetFQDD")
    with lock:
        tick()
        drive = state["drives"].get(target)
        if drive is None:
            return error(400, "Unable to complete the operation because the physical disk %s does not exist." % target, "IDRAC.2.9.STOR026")
        used = {d for v in state["volumes"].values() for d in v["drives"]}
        if action in ("BlinkTarget", "UnBlinkTarget"):
            drive["blink"] = action == "BlinkTarget"
            return JSONResponse({"@Message.ExtendedInfo": [{"Message": "Successfully Completed Request", "MessageId": "Base.1.12.Success"}]})
        if action == "AssignSpare":
            if target in used or drive["spare"]:
                return error(400, "Unable to assign the physical disk as a hot spare because it is not in the Ready state.", "IDRAC.2.9.STOR032")
            drive["spare"] = True
        elif action == "UnassignSpare":
            if not drive["spare"]:
                return error(400, "Unable to complete the operation because the physical disk is not a hot spare.", "IDRAC.2.9.STOR033")
            drive["spare"] = False
        else:
            return error(404, "The action %s is not supported by the resource." % action, "Base.1.12.ActionNotSupported")
        return accepted(action)


@app.get("/{path:path}")
async def read(path: str, request: Request):
    path = "/" + path.rstrip("/")
    with lock:
        tick()
        tree = resources()
        found = copy.deepcopy(tree.get(path))
        if found is None:                                  # a member of a collection: /Collection/<id>
            parent, _, key = path.rpartition("/")
            member = (tree.get(parent) or {}).get("_members", {}).get(key)
            if member is not None:
                found = dict(copy.deepcopy(member), **{"@odata.id": path})
    if found is None:
        return error(404, "Unable to complete the operation because the resource %s entered is not found." % path, "IDRAC.2.9.SYS403")
    members = found.pop("_members", None)
    if members is not None and "$expand" in request.url.query and all(member is not None for member in members.values()):
        found["Members"] = [dict(member, **{"@odata.id": f"{found['@odata.id']}/{key}"}) for key, member in members.items()]
    return JSONResponse(found)


if __name__ == "__main__":
    if not PASSWORD:
        raise SystemExit("Set SIM_PASSWORD to the password the simulated iDRAC should accept.")
    seed()
    # In SIM_CERT_DIR (or /certs when that folder exists) the certificate is kept across restarts, as a real controller keeps its own;
    # otherwise a new one is made every start.
    folder = os.environ.get("SIM_CERT_DIR") or ("/certs" if os.path.isdir("/certs") else tempfile.mkdtemp())
    os.makedirs(folder, exist_ok=True)
    key, cert = os.path.join(folder, MODEL + "-key.pem"), os.path.join(folder, MODEL + "-cert.pem")
    if not (os.path.exists(key) and os.path.exists(cert)):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650", "-keyout", key, "-out", cert,
                        "-subj", "/C=US/O=Dell Inc./OU=Remote Access Group/CN=idrac-" + TAG], check=True, capture_output=True)
    print("Simulated %s (%s, firmware %s), service tag %s, https port %d" % (MODEL_NAME, "iDRAC8" if IDRAC8 else "iDRAC9", FIRMWARE, TAG, PORT), flush=True)
    uvicorn.run(app, host="0.0.0.0", port=PORT, ssl_keyfile=key, ssl_certfile=cert, log_level="warning")
