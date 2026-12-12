"""Self sign-up of customers, confirmation of their e-mail address, and approval by an administrator.

Anyone who can open the portal may ask for an account (when sign-up is switched on). The request has no access at
all: with a mail server set up under Alerts and notifications, the person first confirms their e-mail address through
a link; then the request waits on the Sign-up requests page. An administrator approves it, choosing the tenant
(a new one, with its quota, or an existing one), the role, the regions and the services (KVM virtual machines, VMs on
Kubernetes, or both), or rejects it. The person is told by e-mail either way.

The password chosen at sign-up is kept only as a scrypt hash and becomes the account's password on approval.
"""
import hashlib
import re
import secrets
import threading
import time
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import alerts
import app as core

router = APIRouter()
SIGNUPS_FILE = core.DATA_DIR / "signups.json"
SETTINGS_FILE = core.DATA_DIR / "signup_settings.json"
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})+$")
PHONE_RE = re.compile(r"^[0-9 +()./-]{0,25}$")
VERIFY_SECONDS = 24 * 3600                 # a confirmation link works for a day
UNVERIFIED_KEEP = 48 * 3600                # unconfirmed requests are forgotten after two days
PER_VISITOR, PER_VISITOR_WINDOW = 5, 3600  # sign-ups from one address per hour
MAX_WAITING = 500                          # requests waiting at once, so the list cannot be flooded
WAITING = ("unverified", "pending")
_lock = threading.RLock()
_recent: dict = {}                         # visitor address -> times of their recent sign-ups

core.ROUTE_PERMS[:0] = [("*", r"/api/signups(/.*)?", "access.manage")]
core.ACTIVITY_RULES[:0] = [
    ("PUT", r"/api/signups/settings", lambda g, b: ("Changed sign-up settings", "sign-up " + ("on" if b.get("enabled") else "off"))),
    ("POST", r"/api/signups/(?P<x>[^/]+)/approve", lambda g, b: ("Approved sign-up", f"{g['x']} into tenant {b.get('tenant')} with {', '.join(b.get('services') or [])}")),
    ("POST", r"/api/signups/(?P<x>[^/]+)/reject", lambda g, b: ("Rejected sign-up", g["x"])),
    ("DELETE", r"/api/signups/(?P<x>[^/]+)", lambda g, b: ("Deleted sign-up request", g["x"])),
]
alerts.RULES.append(("account.signup", "Accounts", "Someone signs up and waits for approval", "state", None,
                     "Sent when a new customer has confirmed their e-mail address (or has signed up, when no mail server is set up)."))
alerts.RULE_KINDS["account.signup"] = "state"


# ----------------------------------------------------------------- storage ---
def load_settings() -> dict:
    saved = core.load_json(SETTINGS_FILE, {})
    return {"enabled": saved.get("enabled", True), "verify_email": saved.get("verify_email", True),
            "public_url": saved.get("public_url") or ""}


def load_signups() -> dict:
    """All requests, without the unconfirmed ones that are too old."""
    signups = core.load_json(SIGNUPS_FILE, {})
    now = time.time()
    stale = [sid for sid, s in signups.items() if s["status"] == "unverified" and now - s["at"] > UNVERIFIED_KEEP]
    for sid in stale:
        del signups[sid]
    if stale:
        save_signups(signups)
    return signups


def save_signups(signups: dict):
    core.save_json(SIGNUPS_FILE, signups)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def masked(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}"


def public_base(request: Request) -> str:
    """The address people reach the portal at, for links in e-mails: the one set in the settings, else this request's."""
    configured = load_settings()["public_url"]
    if configured:
        return configured.rstrip("/")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    return f"{proto if proto in ('http', 'https') else 'https'}://{request.url.netloc}"


def verification_on() -> bool:
    return load_settings()["verify_email"] and alerts.mail_channel() is not None


def mail(to: str, subject: str, text: str) -> bool:
    """Sends a mail to one person through the mail server of Alerts and notifications. False when it could not."""
    smtp = alerts.mail_channel()
    if smtp is None:
        return False
    try:
        alerts.smtp_send(smtp, [to], f"[{core.portal_title()}] {subject}", text)
        return True
    except RuntimeError:
        return False


def tell_admins(signup: dict):
    """Sends 'someone is waiting' to the channels of the alert rule for sign-ups, when that rule is switched on."""
    config = alerts.load_config()
    setting = alerts.rule_setting(config, "account.signup")
    if not setting["enabled"]:
        return
    who = signup["name"] + (f" ({signup['company']})" if signup.get("company") else "")
    event = {"state": "alert", "severity": "warning", "rule": "account.signup", "subject": f"New sign-up waiting for approval: {who}",
             "message": f"{who}, {signup['email']}, user name {signup['username']}, wants an account. Approve or reject it on the Sign-up requests page.",
             "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    threading.Thread(target=alerts.deliver, args=(config, setting["channels"], event), daemon=True).start()


def public_view(signup: dict) -> dict:
    keep = ("id", "name", "email", "company", "phone", "country", "username", "status", "created", "verified",
            "address", "decided", "decided_by", "reason", "tenant", "services", "email_confirmed")
    return {key: signup.get(key) for key in keep}


def note_for(username: str, password: str) -> Optional[str]:
    """What a person whose sign-up is not approved is told when they try to sign in (only with the right password)."""
    found = next((s for s in load_signups().values() if s["username"] == username and s["status"] in (*WAITING, "rejected") and s.get("salt")), None)
    if found is None or not secrets.compare_digest(core.hash_password(password, bytes.fromhex(found["salt"]))["hash"], found["hash"]):
        return None
    if found["status"] == "unverified":
        return f"Confirm your e-mail address first: open the link we sent to {masked(found['email'])}."
    if found["status"] == "pending":
        return "Your sign-up is waiting for approval by an administrator. You will get an e-mail when your account is ready."
    return "Your sign-up was not approved." + (f" Reason: {found['reason']}" if found.get("reason") else "")


core.signup_note = note_for


# ----------------------------------------------------------- signing up ---
class SignupSpec(BaseModel):
    name: str
    email: str
    company: str = ""
    phone: str = ""
    country: str = ""
    username: str
    password: str
    website: str = ""                      # left empty by people; filled in by form-filling robots


class VerifySpec(BaseModel):
    token: str


@router.get("/api/auth/signup-info")
def signup_info():
    settings = load_settings()
    return {"enabled": settings["enabled"], "verification": settings["enabled"] and verification_on(),
            "min_password": core.MIN_PASSWORD}


@router.post("/api/auth/signup")
def sign_up(body: SignupSpec, request: Request):
    if not load_settings()["enabled"]:
        raise HTTPException(403, "Sign-up is switched off. Ask the portal's administrator for an account.")
    name, company, country = body.name.strip(), body.company.strip(), body.country.strip()
    email, username, phone = body.email.strip().lower(), body.username.strip().lower(), body.phone.strip()
    if not 2 <= len(name) <= 80:
        raise HTTPException(400, "Give your full name.")
    if len(email) > 254 or not EMAIL_RE.match(email):
        raise HTTPException(400, "Give a valid e-mail address.")
    if len(company) > 80 or len(country) > 60 or not PHONE_RE.match(phone):
        raise HTTPException(400, "Company: at most 80 characters; country: at most 60; phone: digits, spaces and + ( ) - only.")
    if not core.USER_RE.match(username):
        raise HTTPException(400, "User name: 3-32 lowercase letters, digits, '.', '_' or '-'.")
    if len(body.password) < core.MIN_PASSWORD or body.password.lower() == username:
        raise HTTPException(400, f"Password: at least {core.MIN_PASSWORD} characters, and not the same as the user name.")
    verify = verification_on()
    if body.website:                       # a robot: answer as if it worked, keep nothing
        return {"status": "unverified" if verify else "pending"}
    visitor, now = core.visitor_address(request), time.time()
    with _lock:
        recent = [t for t in _recent.get(visitor, []) if now - t < PER_VISITOR_WINDOW]
        if len(recent) >= PER_VISITOR:
            raise HTTPException(429, "Too many sign-ups from your address. Try again in an hour.")
        if len(_recent) > 20000:
            _recent.clear()
        _recent[visitor] = recent + [now]
        signups, users = load_signups(), core.load_users()
        if sum(1 for s in signups.values() if s["status"] in WAITING) >= MAX_WAITING:
            raise HTTPException(503, "Too many sign-ups are waiting. Try again later.")
        if username in users or any(s["username"] == username and s["status"] in (*WAITING, "approved") for s in signups.values()):
            raise HTTPException(409, "This user name is taken. Choose another.")
        if any(s["email"] == email and s["status"] in (*WAITING, "approved") for s in signups.values()) or \
                any((u.get("email") or "") == email for u in users.values()):
            raise HTTPException(409, "There is already an account or a sign-up with this e-mail address.")
        sid = secrets.token_hex(8)
        token = secrets.token_urlsafe(32)
        signup = {"id": sid, "name": name, "email": email, "company": company, "phone": phone, "country": country,
                  "username": username, **core.hash_password(body.password), "status": "unverified" if verify else "pending",
                  "email_confirmed": False, "at": now, "created": time.strftime("%Y-%m-%d %H:%M"), "address": visitor}
        if verify:
            signup.update(token=token_hash(token), token_expires=now + VERIFY_SECONDS)
        signups[sid] = signup
        save_signups(signups)
    if verify:
        link = f"{public_base(request)}/#verify={token}"
        sent = mail(email, "Confirm your e-mail address",
                    f"Hello {name},\n\nThank you for signing up. Open this link within 24 hours to confirm your e-mail address:\n\n{link}\n\n"
                    "After that an administrator reviews your request; you will get another e-mail when your account is ready.\n\n"
                    "If you did not sign up, ignore this mail.")
        if not sent:
            with _lock:
                signups = load_signups()
                signups.pop(sid, None)
                save_signups(signups)
            raise HTTPException(502, "We could not send the confirmation e-mail. Try again later.")
    else:
        tell_admins(signup)
    core.record(username, "Signed up" + (" (e-mail to be confirmed)" if verify else " (waiting for approval)"), email)
    return {"status": signup["status"]}


@router.post("/api/auth/verify")
def verify_email(body: VerifySpec):
    with _lock:
        signups = load_signups()
        digest = token_hash(body.token.strip()[:100])
        found = next((s for s in signups.values() if s["status"] == "unverified" and secrets.compare_digest(s.get("token") or "", digest)), None)
        if found is None or found.get("token_expires", 0) < time.time():
            raise HTTPException(400, "This link is not valid or has expired. Sign up again.")
        found.update(status="pending", email_confirmed=True, verified=time.strftime("%Y-%m-%d %H:%M"))
        found.pop("token", None)
        found.pop("token_expires", None)
        save_signups(signups)
    tell_admins(found)
    core.record(found["username"], "Confirmed e-mail address of sign-up", found["email"])
    return {"ok": True, "name": found["name"]}


# --------------------------------------------------------------- deciding ---
class SettingsSpec(BaseModel):
    enabled: bool
    verify_email: bool = True
    public_url: str = ""


class ApproveSpec(BaseModel):
    tenant: str
    new_tenant: bool = True
    description: str = ""
    quota: core.Quota = core.Quota()
    role: str = "member"
    regions: List[str] = []
    services: List[str] = []


class RejectSpec(BaseModel):
    reason: str = ""


@router.get("/api/signups/settings")
def get_settings():
    return dict(load_settings(), mail_ready=alerts.mail_channel() is not None)


@router.put("/api/signups/settings")
def put_settings(body: SettingsSpec):
    url = body.public_url.strip().rstrip("/")
    if url and not re.match(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?$", url):
        raise HTTPException(400, "Public address: like https://portal.example.com (no path).")
    core.save_json(SETTINGS_FILE, {"enabled": body.enabled, "verify_email": body.verify_email, "public_url": url})
    return {"ok": True}


@router.get("/api/signups")
def list_signups():
    signups = sorted(load_signups().values(), key=lambda s: s["at"], reverse=True)
    return [public_view(s) for s in signups]


def get_signup(signups: dict, sid: str) -> dict:
    found = signups.get(sid)
    if found is None:
        raise HTTPException(404, "Unknown sign-up request.")
    return found


@router.post("/api/signups/{sid}/approve")
def approve(sid: str, body: ApproveSpec, request: Request):
    if body.role == "superadmin":
        raise HTTPException(400, "A customer cannot be a super administrator.")
    if not body.services or any(x not in core.SERVICES for x in body.services):
        raise HTTPException(400, "Choose at least one service: KVM virtual machines, VMs on Kubernetes, or both.")
    with _lock:
        signups = load_signups()
        signup = get_signup(signups, sid)
        if signup["status"] not in ("pending", "rejected"):
            raise HTTPException(409, "Only a request that waits (with its e-mail address confirmed) or was rejected can be approved.")
        users = core.load_users()
        if signup["username"] in users:
            raise HTTPException(409, f"A user called '{signup['username']}' exists already.")
        tenants = core.load_tenants()
        exists = any(t["name"] == body.tenant for t in tenants)
        if body.new_tenant:
            if not core.NAME_RE.match(body.tenant):
                raise HTTPException(400, "Tenant name: lowercase letters, digits and '-', at most 30 characters.")
            if exists:
                raise HTTPException(409, f"A tenant called '{body.tenant}' exists already. Choose it as an existing tenant, or another name.")
            quota = core.check_quota_spec(body.quota)
        elif not exists:
            raise HTTPException(400, "Unknown tenant.")
        if body.new_tenant:          # validated with the tenant in place, then saved together with the user
            tenants.append({"name": body.tenant, "description": (body.description.strip() or signup.get("company") or signup["name"])[:120],
                            "quota": quota, **core.stamp()})
            core.save_json(core.TENANTS_FILE, tenants)
        try:
            access = core.check_user_access(core.UserSpec(username=signup["username"], role=body.role, regions=body.regions,
                                                          tenants=[body.tenant], services=body.services))
        except HTTPException:
            if body.new_tenant:
                core.save_json(core.TENANTS_FILE, [t for t in tenants if t["name"] != body.tenant])
            raise
        users[signup["username"]] = {"salt": signup["salt"], "hash": signup["hash"], **access, "customer": True,
                                     "email": signup["email"], "name": signup["name"], "company": signup.get("company", ""), **core.stamp()}
        core.save_users(users)
        signup.update(status="approved", tenant=body.tenant, services=access["services"], reason="",
                      decided=time.strftime("%Y-%m-%d %H:%M"), decided_by=request.state.user["user"])
        signup.pop("salt", None)
        signup.pop("hash", None)
        save_signups(signups)
    services = " and ".join(core.SERVICES[x] for x in access["services"])
    mailed = mail(signup["email"], "Your account is ready",
                  f"Hello {signup['name']},\n\nYour account has been approved. Sign in at {public_base(request)} with the user name "
                  f"{signup['username']} and the password you chose.\n\nYour account can use: {services}.")
    return {"ok": True, "mailed": mailed}


@router.post("/api/signups/{sid}/reject")
def reject(sid: str, body: RejectSpec, request: Request):
    reason = body.reason.strip()[:300]
    with _lock:
        signups = load_signups()
        signup = get_signup(signups, sid)
        if signup["status"] not in WAITING:
            raise HTTPException(409, "Only a request that is still waiting can be rejected.")
        signup.update(status="rejected", reason=reason, decided=time.strftime("%Y-%m-%d %H:%M"), decided_by=request.state.user["user"])
        signup.pop("token", None)
        save_signups(signups)
    mailed = signup.get("email_confirmed") and mail(signup["email"], "Your sign-up",
                                                    f"Hello {signup['name']},\n\nYour sign-up was not approved." + (f"\n\nReason: {reason}" if reason else ""))
    return {"ok": True, "mailed": bool(mailed)}


@router.delete("/api/signups/{sid}")
def delete_signup(sid: str):
    with _lock:
        signups = load_signups()
        get_signup(signups, sid)
        del signups[sid]
        save_signups(signups)
    return {"ok": True}
