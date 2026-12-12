"""Alerts and notifications.

After every look of the monitor, what was found is compared with the alert rules. Something that is newly wrong is
sent once to the channels chosen for its rule; when it is fine again, that is sent as well. Channels are a Slack
webhook, a Microsoft Teams webhook, any other webhook, or e-mail. Webhook addresses and the mail password are
secrets: they are kept in the portal's data folder, readable by the portal's account only, and never sent back.
"""
import json
import os
import re
import secrets
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import app as core
import monitor

router = APIRouter()
CONFIG_FILE = core.DATA_DIR / "notify.json"
STATE_FILE = core.DATA_DIR / "alert_state.json"
LOG_FILE = core.DATA_DIR / "alert_log.json"
KINDS = {"slack": "Slack", "teams": "Microsoft Teams", "webhook": "Webhook", "email": "E-mail"}
PARTS = ["Processors", "Memory", "Storage", "Fans", "Power supplies", "Temperatures", "Voltages", "Batteries", "Intrusion"]
# The alert rules. kind: 'state' (on or off), 'health' (a level: warning and worse, or critical only), 'above' (a number).
RULES = [
    ("node.offline", "Nodes", "A KVM node stops answering", "state", None, "The portal cannot reach the node over SSH."),
    ("server.unreachable", "Servers", "A server's controller stops answering", "state", None, "The portal cannot reach the iDRAC, or it shows a certificate the portal does not trust."),
    ("server.poweroff", "Servers", "A server is powered off", "state", None, "The server was on and is now off."),
    ("server.health", "Servers", "A server's overall health gets worse", "health", None, "The health the controller reports for the whole server."),
    *[(f"server.part.{part}", "Server components", f"{part}: health gets worse", "health", None, "") for part in PARTS],
    ("portal.address", "Portal", "The public address of the portal changes", "state", None,
     "With a temporary Cloudflare link the address is new after every restart: this sends the new one, so you always have the address that works."),
    ("server.inlet", "Thresholds", "Inlet temperature is above", "above", "°C", "The air going into the server: a sign of a cooling problem in the room or rack."),
    ("server.watts", "Thresholds", "Power draw is above", "above", "W", "What the server draws from its power supplies."),
]
RULE_KINDS = {rule: kind for rule, _g, _l, kind, _u, _h in RULES}
DEFAULT_VALUES = {"server.inlet": 35, "server.watts": 800}
LEVELS = {"warning": 1, "critical": 2}
_lock = threading.RLock()

core.PERMISSIONS["monitoring.manage"] = "Set up alerts, notification channels and how long history is kept"
core.ROLES["superadmin"]["permissions"] = list(core.PERMISSIONS)
core.ROUTE_PERMS[:0] = [("*", r"/api/(notify|monitor)(/.*)?", "monitoring.manage")]
core.ACTIVITY_RULES[:0] = [
    ("PUT", r"/api/notify/channels/(?P<c>[^/]+)", lambda g, b: ("Saved notification channel", f"{b.get('name')} ({b.get('kind')})")),
    ("DELETE", r"/api/notify/channels/(?P<c>[^/]+)", lambda g, b: ("Deleted notification channel", g["c"])),
    ("POST", r"/api/notify/channels/(?P<c>[^/]+)/test", lambda g, b: ("Sent a test notification", g["c"])),
    ("PUT", r"/api/notify/rules", lambda g, b: ("Changed alert rules", f"{sum(1 for r in (b.get('rules') or {}).values() if r.get('enabled'))} rules on")),
]


def load_config() -> dict:
    saved = core.load_json(CONFIG_FILE, {})
    return {"channels": saved.get("channels") or {}, "rules": saved.get("rules") or {}, "recovery": saved.get("recovery", True), "confirm_looks": saved.get("confirm_looks", 2)}


def save_config(config: dict):
    core.save_json(CONFIG_FILE, config)
    os.chmod(CONFIG_FILE, 0o600)               # holds webhook addresses and the mail password


def rule_setting(config: dict, rule: str) -> dict:
    saved = config["rules"].get(rule) or {}
    return {"enabled": bool(saved.get("enabled")), "channels": [c for c in saved.get("channels") or [] if c in config["channels"]],
            "level": saved.get("level") if saved.get("level") in LEVELS else "warning", "value": saved.get("value", DEFAULT_VALUES.get(rule))}


# ---------------------------------------------------------------- sending ---
class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A webhook answers by itself. One that sends the portal on to another address is not followed there."""
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(NoRedirect)


def post_json(url: str, payload: dict):
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "User-Agent": "kvm-portal"}, method="POST")
    try:
        with _opener.open(request, timeout=15) as response:
            if response.status >= 300:
                raise RuntimeError(f"the receiver answered {response.status}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"the receiver answered {exc.code}")
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"the receiver cannot be reached ({getattr(exc, 'reason', exc)})")


def send(channel: dict, event: dict):
    """Sends one event to one channel. Raises RuntimeError with a short reason when it could not be delivered."""
    resolved = event["state"] == "resolved"
    headline = f"{'RESOLVED' if resolved else event['severity'].upper()}: {event['subject']}"
    text = f"{event['message']}\n{event['time']} - {core.portal_title()}"
    kind = channel["kind"]
    if kind == "slack":
        post_json(channel["url"], {"text": f"*{headline}*\n{text}"})
    elif kind == "teams":
        colour = "Good" if resolved else "Attention" if event["severity"] == "critical" else "Warning"
        post_json(channel["url"], {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
            "body": [{"type": "TextBlock", "text": headline, "weight": "Bolder", "size": "Medium", "color": colour, "wrap": True},
                     {"type": "TextBlock", "text": event["message"], "wrap": True}, {"type": "TextBlock", "text": f"{event['time']} - {core.portal_title()}", "isSubtle": True, "wrap": True}]}}]})
    elif kind == "webhook":
        post_json(channel["url"], {key: event[key] for key in ("state", "severity", "rule", "subject", "message", "time")} | {"source": "kvm-portal"})
    elif kind == "email":
        smtp_send(channel["smtp"], channel["smtp"]["to"], f"[{core.portal_title()}] {headline}", text)
    else:
        raise RuntimeError("unknown kind of channel")


def smtp_send(smtp: dict, to: list, subject: str, text: str):
    """Sends one plain-text mail through an e-mail channel's mail server. Raises RuntimeError when it cannot."""
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = subject, smtp["sender"], ", ".join(to)
    message.set_content(text)
    try:
        if smtp["security"] == "ssl":
            server = smtplib.SMTP_SSL(smtp["host"], smtp["port"], timeout=20, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(smtp["host"], smtp["port"], timeout=20)
        with server:
            if smtp["security"] == "starttls":
                server.starttls(context=ssl.create_default_context())
            if smtp.get("user"):
                server.login(smtp["user"], smtp.get("password") or "")
            server.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        raise RuntimeError(f"the mail server refused or cannot be reached ({str(exc)[:160]})")


def mail_channel() -> Optional[dict]:
    """The mail server settings of the first e-mail channel that is switched on, or None."""
    for channel in load_config()["channels"].values():
        if channel.get("kind") == "email" and channel.get("enabled", True) and channel.get("smtp"):
            return channel["smtp"]
    return None


def deliver(config: dict, channel_ids: list, event: dict) -> dict:
    sent, failed = [], []
    for cid in channel_ids:
        channel = config["channels"].get(cid)
        if not channel or not channel.get("enabled", True):
            continue
        try:
            send(channel, event)
            sent.append(channel["name"])
        except RuntimeError as exc:
            failed.append(f"{channel['name']}: {exc}")
    return {"sent": sent, "failed": failed}


def remember(event: dict):
    with _lock:
        log = core.load_json(LOG_FILE, [])
        log.insert(0, event)
        core.save_json(LOG_FILE, log[:500])


# ------------------------------------------------------------- evaluating ---
def problems_now(found: dict, config: dict) -> dict:
    """Everything that is wrong at this look and has its rule switched on: {key: (rule, subject, severity, message)}."""
    out = {}

    def add(rule: str, subject: str, severity: str, message: str, extra: str = ""):
        if rule_setting(config, rule)["enabled"]:
            out[f"{rule}|{subject}{extra}"] = (rule, subject, severity, message)

    for name, node in (found.get("nodes") or {}).items():
        if not node.get("online"):
            add("node.offline", name, "critical", f"KVM node {name} is not answering. {node.get('error') or ''}".strip())
    for name, server in (found.get("servers") or {}).items():
        if not server.get("online"):
            add("server.unreachable", name, "critical", f"The controller of server {name} is not answering. {server.get('error') or ''}".strip())
            continue
        if server.get("power") == "off":
            add("server.poweroff", name, "warning", f"Server {name} is powered off.")
        for rule, label, health in [("server.health", "overall health", server.get("health"))] + [(f"server.part.{part}", part, state) for part, state in (server.get("parts") or {}).items()]:
            if health in LEVELS and LEVELS[health] >= LEVELS[rule_setting(config, rule)["level"]]:
                add(rule, name, health, f"Server {name}: {label} is {health}.")
        for rule, value, label, unit in [("server.inlet", server.get("inlet"), "inlet temperature", "°C"), ("server.watts", server.get("watts"), "power draw", "W")]:
            limit = rule_setting(config, rule)["value"]
            if isinstance(value, (int, float)) and isinstance(limit, (int, float)) and value > limit:
                add(rule, name, "warning", f"Server {name}: {label} is {round(value, 1)} {unit}, above the limit of {limit} {unit}.")
    return out


TUNNEL = os.environ.get("PORTAL_TUNNEL", "tunnel:2000")      # where the Cloudflare tunnel beside the portal says what its address is


def public_address() -> str:
    """The address the portal has on the internet through the Cloudflare tunnel, or '' when there is no tunnel."""
    try:
        with urllib.request.urlopen(f"http://{TUNNEL}/quicktunnel", timeout=4) as response:
            host = str(json.loads(response.read()).get("hostname") or "")
    except (urllib.error.URLError, OSError, ValueError):
        return ""
    return "https://" + host if re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", host) else ""


def evaluate(found: dict):
    """Called after every look: sends what is newly wrong and what is fine again."""
    address = public_address()
    with _lock:
        config = load_config()
        state = core.load_json(STATE_FILE, {})
        active, pending = state.get("active") or {}, state.get("pending") or {}
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        wrong = problems_now(found, config)
        events = []
        known = state.get("public_address") or ""
        if address and address != known:       # a new address after a restart: tell where the portal is now
            if rule_setting(config, "portal.address")["enabled"]:
                events.append({"state": "alert", "rule": "portal.address", "subject": "Public address of the portal", "severity": "warning", "time": now,
                               "message": f"The portal is now reachable at {address}" + (f" (it was {known})." if known else ".")})
            known = address
        for key, (rule, subject, severity, message) in wrong.items():
            if key in active:
                if LEVELS.get(severity, 0) > LEVELS.get(active[key]["severity"], 0):      # it got worse: say so once
                    active[key].update(severity=severity, message=message)
                    events.append({"state": "alert", "rule": rule, "subject": subject, "severity": severity, "message": message, "time": now})
                continue
            needed = int(config["confirm_looks"]) if rule in ("node.offline", "server.unreachable") else 1      # a single missed answer is not an outage
            pending[key] = pending.get(key, 0) + 1
            if pending[key] >= max(1, needed):
                pending.pop(key, None)
                active[key] = {"rule": rule, "subject": subject, "severity": severity, "message": message, "since": now}
                events.append({"state": "alert", "rule": rule, "subject": subject, "severity": severity, "message": message, "time": now})
        for key in [k for k in pending if k not in wrong]:
            pending.pop(key)
        for key in [k for k in active if k not in wrong]:
            gone = active.pop(key)
            if config["recovery"]:
                events.append({"state": "resolved", "rule": gone["rule"], "subject": gone["subject"], "severity": gone["severity"], "time": now,
                               "message": f"Fine again (was: {gone['message']}) It lasted since {gone['since']}."})
        core.save_json(STATE_FILE, {"active": active, "pending": pending, "public_address": known})
    for event in events:
        result = deliver(config, rule_setting(config, event["rule"])["channels"], event)
        remember(dict(event, **result))


monitor.after_look.append(evaluate)


# -------------------------------------------------------------------- API ---
def public_channel(cid: str, channel: dict) -> dict:
    smtp = channel.get("smtp") or {}
    where = re.sub(r"^(https?://[^/]+).*$", r"\1/...", channel.get("url") or "") if channel["kind"] != "email" else f"{', '.join(smtp.get('to') or [])} through {smtp.get('host')}:{smtp.get('port')}"
    return {"id": cid, "name": channel["name"], "kind": channel["kind"], "kind_name": KINDS[channel["kind"]], "enabled": channel.get("enabled", True), "where": where,
            "smtp": {key: smtp.get(key) for key in ("host", "port", "security", "user", "sender", "to")} if channel["kind"] == "email" else None}


@router.get("/api/notify")
def overview():
    config = load_config()
    state = core.load_json(STATE_FILE, {})
    return {"kinds": [{"id": key, "name": label} for key, label in KINDS.items()],
            "channels": [public_channel(cid, channel) for cid, channel in sorted(config["channels"].items(), key=lambda item: item[1]["name"].lower())],
            "rules": [dict(rule_setting(config, rule), id=rule, group=group, label=label, kind=kind, unit=unit, hint=hint) for rule, group, label, kind, unit, hint in RULES],
            "recovery": config["recovery"], "confirm_looks": config["confirm_looks"],
            "active": sorted(({"key": key, **value} for key, value in (state.get("active") or {}).items()), key=lambda a: a["since"], reverse=True),
            "log": core.load_json(LOG_FILE, [])[:100], "monitor": monitor.read_settings(), "public_address": public_address()}


class Smtp(BaseModel):
    host: str
    port: int = 587
    security: str = "starttls"                 # none, starttls or ssl
    user: str = ""
    password: Optional[str] = None             # empty when editing = keep the saved one
    sender: str
    to: List[str]


class Channel(BaseModel):
    name: str
    kind: str
    enabled: bool = True
    url: Optional[str] = None                  # empty when editing = keep the saved address
    smtp: Optional[Smtp] = None


ADDRESS_RE = re.compile(r"^[^@\s,;<>]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")


@router.put("/api/notify/channels/{cid}")
def save_channel(cid: str, body: Channel):
    if not re.match(r"^(new|[a-f0-9]{8})$", cid):
        raise HTTPException(400, "That is not a notification channel.")
    name = body.name.strip()
    if not 1 <= len(name) <= 40:
        raise HTTPException(400, "Give the channel a name of up to 40 characters.")
    if body.kind not in KINDS:
        raise HTTPException(400, "Choose the kind of channel.")
    with _lock:
        config = load_config()
        old = config["channels"].get(cid) or {}
        if cid != "new" and not old:
            raise HTTPException(404, "That channel no longer exists.")
        if any(c["name"].lower() == name.lower() for other, c in config["channels"].items() if other != cid):
            raise HTTPException(409, "Another channel already has that name.")
        channel = {"name": name, "kind": body.kind, "enabled": body.enabled, "url": None, "smtp": None}
        if body.kind == "email":
            smtp = body.smtp
            if smtp is None:
                raise HTTPException(400, "Give the mail server and the addresses.")
            host = smtp.host.strip()
            recipients = [a.strip() for a in smtp.to if a.strip()]
            if not re.match(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,250}[A-Za-z0-9])?$", host) or not 1 <= smtp.port <= 65535 or smtp.security not in ("none", "starttls", "ssl"):
                raise HTTPException(400, "Mail server: its name or address, a port between 1 and 65535, and how the connection is secured.")
            if not ADDRESS_RE.match(smtp.sender.strip()) or not 1 <= len(recipients) <= 20 or any(not ADDRESS_RE.match(a) for a in recipients):
                raise HTTPException(400, "Give a sender address and one to twenty recipient addresses, such as noc@example.com.")
            saved_password = (old.get("smtp") or {}).get("password") if old.get("kind") == "email" else None
            if saved_password and not smtp.password and (old["smtp"].get("host"), old["smtp"].get("port")) != (host, smtp.port):
                # the saved password goes to whatever answers there: never to another mail server without typing it again
                raise HTTPException(400, "The mail server changed: type the password of the mail account again.")
            channel["smtp"] = {"host": host, "port": smtp.port, "security": smtp.security, "user": smtp.user.strip(), "password": smtp.password or saved_password or "",
                               "sender": smtp.sender.strip(), "to": recipients}
        else:
            url = (body.url or "").strip() or (old.get("url") if old.get("kind") == body.kind else "")
            if not re.match(r"^https?://[^\s'\"<>]{6,1000}$", url or "", re.I):
                raise HTTPException(400, "Give the webhook address: it starts with https:// (or http://)." if not old else "That webhook address cannot be used.")
            channel["url"] = url
        if cid == "new":
            cid = secrets.token_hex(4)
        config["channels"][cid] = channel
        save_config(config)
    return public_channel(cid, channel)


@router.delete("/api/notify/channels/{cid}")
def delete_channel(cid: str):
    with _lock:
        config = load_config()
        if config["channels"].pop(cid, None) is None:
            raise HTTPException(404, "That channel no longer exists.")
        for rule in config["rules"].values():
            rule["channels"] = [c for c in rule.get("channels") or [] if c != cid]
        save_config(config)
    return {"ok": True}


@router.post("/api/notify/channels/{cid}/test")
def test_channel(cid: str):
    channel = load_config()["channels"].get(cid)
    if channel is None:
        raise HTTPException(404, "That channel no longer exists.")
    event = {"state": "alert", "severity": "warning", "rule": "test", "subject": "Test notification", "time": time.strftime("%Y-%m-%d %H:%M:%S"),
             "message": "This is a test from the VM Manager portal. If you can read it, this channel works."}
    try:
        send(channel, event)
    except RuntimeError as exc:
        raise HTTPException(502, f"The test could not be delivered: {exc}.")
    return {"ok": True}


class RuleSetting(BaseModel):
    enabled: bool = False
    channels: List[str] = []
    level: str = "warning"
    value: Optional[float] = None


class RulesChange(BaseModel):
    rules: Dict[str, RuleSetting]
    recovery: bool = True
    confirm_looks: int = 2


@router.put("/api/notify/rules")
def save_rules(body: RulesChange):
    if not 1 <= body.confirm_looks <= 10:
        raise HTTPException(400, "Wait for 1 to 10 looks before a node or controller counts as not answering.")
    with _lock:
        config = load_config()
        rules = {}
        for rule, setting in body.rules.items():
            kind = RULE_KINDS.get(rule)
            if kind is None:
                raise HTTPException(400, f"'{rule}' is not an alert rule.")
            if setting.level not in LEVELS or any(c not in config["channels"] for c in setting.channels):
                raise HTTPException(400, "Choose a level and channels from the ones offered.")
            if kind == "above" and setting.enabled and (setting.value is None or not 1 <= setting.value <= 100000):
                raise HTTPException(400, "Give the limit for every threshold alert that is switched on.")
            rules[rule] = {"enabled": setting.enabled, "channels": list(dict.fromkeys(setting.channels)), "level": setting.level, "value": setting.value}
        config.update(rules=rules, recovery=body.recovery, confirm_looks=body.confirm_looks)
        save_config(config)
    return {"ok": True}
