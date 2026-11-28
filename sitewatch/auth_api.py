"""Public and account endpoints: plans, contact form, sign up, login, onboarding, team, billing."""
import hmac
import logging
import os
import secrets
import time

from flask import Blueprint, Response, abort, g, jsonify, redirect, request, session

from . import accounts, billing, db, discounts, google_auth, gsc, mailer, plans, sessions, sites, storage, totp, turnstile, uptime_tool, vault, whatsapp
from .security import browser_bind, client_ip, limited, same_browser, sha
from .ctx import SUPPORT_MINUTES, login_required, mfa_state, need, signed_out, workspace_required

log = logging.getLogger("sitewatch.auth")
LOGO_MAX = 1536 * 1024
LOGO_TYPES = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"RIFF": "image/webp"}


def request_country():
    """Two-letter country code from the hosting or CDN geo headers (Vercel, Cloudflare), or None."""
    for h in ("X-Vercel-IP-Country", "CF-IPCountry", "X-Country-Code"):
        v = (request.headers.get(h) or "").strip().upper()
        if len(v) == 2 and v.isalpha() and v not in ("XX", "T1"):
            return v
    return os.environ.get("DEV_COUNTRY", "").strip().upper()[:2] or None


def app_url():
    return os.environ.get("APP_URL", "http://localhost:3000").rstrip("/")


def blueprint(cfg):
    bp = Blueprint("auth_api", __name__, url_prefix="/api")

    def body():
        return request.get_json(silent=True) or {}

    def sign_in(user, ws_id=None, remember=True):
        session.clear()          # the sign-up and Google steps are over
        sessions.start(user, ws_id, remember)

    def load_workspace(user, ws_id=None):
        """Set the request's user and workspace the way a later request would (the one the session names, else the first), so the answer to
        a sign-in already says where the person belongs. Without it an existing member would look like someone with no company yet."""
        mine = accounts.memberships(user["id"])
        chosen = next((w for w in mine if w["id"] == ws_id), None) or (mine[0] if mine else None)
        g.user, g.impersonating = user, None
        g.ws, g.role = (chosen, chosen["role"]) if chosen else (None, None)
        if chosen:
            sessions.update(ws=chosen["id"])

    def discount_limited():
        """Discount codes are tried at checkout as well as in the check box, so all of them share one allowance."""
        return limited("discount", 10, 20) or limited("discount-ws", 10, 20, key=str(g.ws["id"]))

    def announcement():
        a = db.kv_get("announcement")
        if not a or not g.ws:
            return None
        paying = not g.ws["comped"] and g.ws["plan_status"] in ("active", "past_due")
        return a["message"] if a["audience"] == "everyone" or (a["audience"] == "paying") == paying else None

    def own_view(w):
        """People limited to selected websites are shown the number they can open, not the workspace total."""
        if g.site_access is not None:
            n = db.q1("SELECT COUNT(*) n FROM sites WHERE workspace_id=? AND id = ANY(?)", (g.ws["id"], list(g.site_access)))["n"] if g.site_access else 0
            w["usage"] = {**w["usage"], "sites": n}
        return w

    def me_payload():
        mine = accounts.memberships(g.user["id"]) if g.user else []
        # Worked out from the stored account, not g.user: while a code is still owed, ctx.load() hands out a copy with is_super turned off,
        # and asking mfa_state about that copy would answer "nothing owed".
        pending = mfa_state(accounts.user_by_id(g.user["id"])) if g.user else None
        return {
            "authenticated": bool(g.user),
            "user": {**accounts.public_user(g.user), **({"is_super": False} if pending else {})} if g.user else None,
            "mfa_pending": pending,
            "workspaces": [{"id": w["id"], "name": w["name"], "role": w["role"], "logo_url": w["logo_url"]} for w in mine],
            "workspace": own_view(accounts.public_workspace(g.ws, g.role)) if g.ws else None,
            "announcement": announcement(),
            "session_seconds_left": max(0, int(g.session["expires"] - time.time())) if g.user else None,
            "session_final": sessions.final() if g.user else None,
            "access_seconds_left": max(0, int(g.session["access_expires"] - time.time())) if g.user else None,
            "support": {"until": g.impersonating["until"], "reason": g.impersonating["reason"], "mode": g.impersonating["mode"]}
            if g.impersonating else None,
        }

    # ---- public ----------------------------------------------------------
    @bp.get("/plans")
    def public_plans():
        """Prices are in US dollars for everyone."""
        resp = jsonify(plans.public("USD"))
        resp.headers["Cache-Control"] = "public, max-age=300"
        return resp

    @bp.post("/contact")
    def contact():
        if limited("contact", 10, 3):
            return jsonify(error="Too many messages. Try again later."), 429
        d = body()
        name, message = (d.get("name") or "").strip(), (d.get("message") or "").strip()
        email = accounts.norm_email(d.get("email"))
        if not name or len(message) < 5:
            raise ValueError("Tell us your name and how we can help.")
        to = os.environ.get("CONTACT_TO") or os.environ.get("ADMIN_EMAIL")
        text = f"From: {name} <{email}>\nCompany: {d.get('company') or '-'}\nTopic: {d.get('topic') or '-'}\n\n{message}"
        ok = mailer.send(to, f"SiteRadar enquiry from {name}", text, reply_to=email) if to else False
        db.exec("INSERT INTO admin_audit(ts, action, detail) VALUES (?,?,?)", (time.time(), "contact", text[:2000]))
        return jsonify(sent=True, emailed=ok)

    @bp.get("/logos/<int:ws_id>")
    def logo(ws_id):
        data = storage.get(f"logo/{ws_id}")
        info = storage.info(f"logo/{ws_id}")
        if not data or not info:
            abort(404)
        return Response(data, mimetype=info["mime"], headers={"Cache-Control": "public, max-age=3600"})

    # ---- sign up and login -----------------------------------------------
    @bp.post("/auth/register")
    def register():
        if limited("register", 60, 10):
            return jsonify(error="Too many sign-ups from this network. Try again later."), 429
        data = body()
        if turnstile.enabled() and not turnstile.verify(data.get("turnstile_token"), client_ip()):
            return jsonify(error="We could not confirm you are a person. Please complete the check and try again.", code="captcha"), 400
        user = accounts.register(data, request_country() or str(data.get("country") or ""))
        session["signup"] = accounts.signup_proof(user)
        return jsonify(email=user["email"]), 201

    @bp.get("/geo")
    def geo():
        """Which country the visitor is in, from the headers our host or CDN adds. Null when unknown."""
        resp = jsonify(country=request_country())
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["Vary"] = "X-Vercel-IP-Country, CF-IPCountry, X-Country-Code"
        return resp

    @bp.post("/auth/verify")
    def verify():
        if limited("verify", 15, 20):
            return jsonify(error="Too many attempts. Try again in a few minutes."), 429
        user, password_kept = accounts.verify_email(body().get("email"), body().get("code"), session.get("signup"))
        if not password_kept:
            return jsonify(reset_password=True, email=user["email"])
        sign_in(user)
        load_workspace(user)
        return jsonify(me_payload())

    @bp.post("/auth/resend")
    def resend():
        user = accounts.user_by_email((body().get("email") or "").strip())
        if user and not user["email_verified"]:
            accounts.send_code(user, "verify")
        return jsonify(ok=True)

    @bp.post("/auth/login")
    def login():
        if limited("login", 15, 10) or limited("login-account", 15, 10, key=(body().get("email") or "").strip().lower()[:200] or "-"):
            return jsonify(error="Too many attempts. Try again in 15 minutes.", code="rate"), 429
        try:
            user = accounts.login(body().get("email"), body().get("password"))
        except accounts.AuthError as e:
            if e.code == "unverified":          # the password was right, so this browser may keep it when it confirms the address
                session["signup"] = accounts.signup_proof(accounts.user_by_email(body().get("email").strip()))
            raise
        sign_in(user, remember=body().get("remember", True))
        g.user, g.impersonating = user, None
        mine = accounts.memberships(user["id"])
        g.ws, g.role = (mine[0], mine[0]["role"]) if mine else (None, None)
        if g.ws:
            sessions.update(ws=g.ws["id"])
        return jsonify(me_payload())

    @bp.get("/auth/providers")
    def providers():
        return jsonify(google=google_auth.configured())

    @bp.post("/tools/uptime-check")
    def uptime_check():
        """The free uptime checker. Public, so it is rate limited per visitor and per target, and sits behind the bot check when that is on."""
        d = body()
        if limited("uptime_tool", 10, 8):
            return jsonify(error="You have checked a lot of addresses. Please try again in a few minutes."), 429
        if turnstile.enabled() and not turnstile.verify(d.get("turnstile_token"), client_ip()):
            return jsonify(error="Please complete the security check and try again.", code="captcha"), 400
        url = sites.normalise_url(d.get("url"))
        if limited("uptime_tool_host", 10, 5, key=url.split("//")[-1].split("/")[0].lower()):
            return jsonify(error="That website was checked several times just now. Please wait a few minutes."), 429
        return jsonify(uptime_tool.run(url))

    @bp.get("/whatsapp/webhook")
    def whatsapp_hook_check():
        """Meta calls this once when the webhook is saved in the app dashboard."""
        want = os.environ.get("WHATSAPP_VERIFY_TOKEN")
        if want and request.args.get("hub.mode") == "subscribe" and hmac.compare_digest(request.args.get("hub.verify_token", ""), want):
            return request.args.get("hub.challenge", ""), 200
        return "", 403

    @bp.post("/whatsapp/webhook")
    def whatsapp_hook():
        """Delivery receipts only: sent, delivered, read, failed. Nobody can reply to these alerts, so nothing else is read."""
        if not whatsapp.valid_signature(request.get_data(), request.headers.get("X-Hub-Signature-256")):
            return "", 403
        try:
            for entry in (request.get_json(silent=True) or {}).get("entry", []):
                for change in entry.get("changes", []):
                    for st in (change.get("value") or {}).get("statuses", []):
                        errs = st.get("errors") or [{}]
                        whatsapp.record_status(st.get("id"), st.get("status"), (errs[0].get("title") or "")[:200] if st.get("status") == "failed" else "")
        except Exception:
            log.exception("WhatsApp status update failed")
        return "", 200

    @bp.get("/gsc/callback")
    def gsc_callback():
        """Google sends the owner back here after they approve (or refuse) read-only Search Console access for one website."""
        st = gsc.take_state(request.args.get("state", "")) if request.args.get("state") else None
        if not st:
            return redirect(app_url() + "/overview")
        # The approval must come back to the same signed-in person who asked for it, who may still manage that website. Otherwise someone
        # could send their own approval link to another person and collect that person's Search Console access.
        if not g.user:
            return redirect(app_url() + "/login")
        support = g.impersonating and g.impersonating["ws"] == st["ws_id"] and g.impersonating["mode"] == "edit"
        if g.user["id"] != st["user_id"] or not (support or accounts.role_in(g.user["id"], st["ws_id"]) in ("owner", "admin")):
            log.warning("Search Console approval for %s refused: user %s is not the one who asked", st["site_id"], g.user["id"])
            return redirect(app_url() + "/overview")
        back = f"{app_url()}/websites/{st['site_id']}?tab=analytics"
        code, site = request.args.get("code"), sites.get(st["ws_id"], st["site_id"])
        if request.args.get("error") or not code or not site:
            return redirect(back + "&gsc=denied")
        try:
            prop, _why = gsc.connect(site, code, st.get("who", ""))
            if prop:
                gsc.refresh(site)
        except Exception:
            log.exception("Search Console connection failed for %s", st["site_id"])
            return redirect(back + "&gsc=error")
        return redirect(back + ("&gsc=ok" if prop else "&gsc=noproperty"))

    @bp.get("/auth/google/start")
    def google_start():
        if not google_auth.configured():
            return redirect(app_url() + "/login?error=google")
        state = secrets.token_urlsafe(24)
        session.clear()
        session["oauth_state"] = state
        ua, net, family = browser_bind()
        db.exec("INSERT INTO oauth_states(state_hash, created, ua_hash, ip_net, ip_family) VALUES (?,?,?,?,?)", (sha(state), time.time(), ua, net, family))
        db.exec("DELETE FROM oauth_states WHERE created<?", (time.time() - 3600,))
        return redirect(google_auth.auth_url(state))

    @bp.get("/auth/google/callback")
    def google_callback():
        expected = session.pop("oauth_state", None)
        if request.args.get("error"):
            log.warning("Google sign-in refused by Google: %s", request.args.get("error"))
            return redirect(app_url() + "/login?error=google")
        state, code = request.args.get("state", ""), request.args.get("code")
        # The state must be one we issued, used once, within ten minutes. It is proved to belong to this browser either by the cookie saved
        # at the start, or, when the browser dropped that cookie, by the database row matching this browser's user agent and network.
        row = db.q1("UPDATE oauth_states SET used=1 WHERE state_hash=? AND used=0 AND created>? RETURNING *", (sha(state), time.time() - 600)) if state else None
        cookie_ok = bool(expected) and bool(state) and hmac.compare_digest(expected, state)
        if not code or not (cookie_ok or (row and same_browser(row))):
            log.warning("Google sign-in: state check failed (cookie present: %s, state known: %s, same browser: %s, APP_URL: %s)",
                        bool(expected), bool(row), bool(row and same_browser(row)), app_url())
            return redirect(app_url() + "/login?error=google")
        if not cookie_ok:
            log.info("Google sign-in accepted without the cookie (the browser did not send it back)")
        try:
            user, _created = accounts.google_user(google_auth.profile_for(request.args["code"]), request_country())
        except accounts.AuthError as e:
            return redirect(app_url() + "/login?error=" + e.code)
        except Exception:
            log.exception("Google sign-in failed")
            return redirect(app_url() + "/login?error=google")
        mine = accounts.memberships(user["id"])
        ws_id = mine[0]["id"] if mine else None
        # Signing in on this redirect needs the browser to keep a cookie set on a redirect, which some do not. So also hand back a one-time
        # ticket that the /auth/done page trades for the session with an ordinary request.
        ticket = secrets.token_urlsafe(32)
        ua, net, family = browser_bind()
        db.exec("INSERT INTO login_tickets(token_hash, user_id, ws_id, created, ua_hash, ip_net, ip_family) VALUES (?,?,?,?,?,?,?)",
                (sha(ticket), user["id"], ws_id, time.time(), ua, net, family))
        db.exec("DELETE FROM login_tickets WHERE created<?", (time.time() - 3600,))
        sign_in(user, ws_id)
        return redirect(app_url() + "/auth/done?t=" + ticket)

    @bp.post("/auth/ticket")
    def exchange_ticket():
        """Trade the one-time ticket from Google sign-in for a session. Valid for two minutes, once, from the same browser."""
        if limited("ticket", 5, 20):
            return jsonify(error="Too many attempts. Try again later."), 429
        t = str(body().get("t") or "")
        row = db.q1("UPDATE login_tickets SET used=1 WHERE token_hash=? AND used=0 AND created>? RETURNING *", (sha(t), time.time() - 120)) if t else None
        if not row or not same_browser(row):
            return jsonify(error="That sign-in link has expired. Please try again.", code="bad_ticket"), 400
        user = accounts.user_by_id(row["user_id"])
        if not user or user["disabled"]:
            return jsonify(error="This account is not available.", code="disabled"), 403
        sign_in(user, row["ws_id"])
        load_workspace(user, row["ws_id"])
        return jsonify(me_payload())

    # ---- two-factor sign-in for super admins ---------------------------------------------------
    def super_user():
        user = accounts.user_by_id(g.session["user_id"])
        if not user or not user["is_super"] or user["disabled"]:
            abort(404)
        return user

    def spent_code(user, code):
        """True for a right code that has not been used before. The step is claimed in the same statement that checks it."""
        secret = vault.unseal(user["totp_secret"]) if user["totp_secret"] else None
        step = totp.verify(secret, code, user["totp_last"]) if secret else None
        return step is not None and bool(db.q1("UPDATE users SET totp_last=? WHERE id=? AND totp_last<? RETURNING id", (step, user["id"], step)))

    def mfa_done(user):
        sessions.update(mfa=True)
        g.user = accounts.user_by_id(user["id"])
        return jsonify(me_payload())

    @bp.post("/auth/2fa/setup")
    @login_required
    def mfa_setup():
        """Start enrolling an authenticator app: a new secret to add to it. Nothing is switched on until a code from it is confirmed."""
        user = super_user()
        if user["totp_enabled"]:
            raise ValueError("Two-factor sign-in is already on for this account.")
        secret = totp.new_secret()
        db.exec("UPDATE users SET totp_secret=?, totp_last=0 WHERE id=?", (vault.seal(secret), user["id"]))
        return jsonify(secret=secret, uri=totp.uri(secret, user["email"]))

    @bp.post("/auth/2fa/enable")
    @login_required
    def mfa_enable():
        user = super_user()
        if limited("2fa", 15, 10, key=str(user["id"])):
            return jsonify(error="Too many attempts. Try again in 15 minutes.", code="rate"), 429
        if user["totp_enabled"] or not user["totp_secret"]:
            raise ValueError("Start the setup first.")
        if not spent_code(user, body().get("code")):
            return jsonify(error="That code is not right. Check the code in your app and try again.", code="bad_code"), 400
        db.exec("UPDATE users SET totp_enabled=1 WHERE id=?", (user["id"],))
        db.exec("INSERT INTO admin_audit(ts, admin_id, action, detail) VALUES (?,?,?,?)", (time.time(), user["id"], "2fa.enable", "Two-factor sign-in switched on"))
        return mfa_done(user)

    @bp.post("/auth/2fa/verify")
    @login_required
    def mfa_verify():
        user = super_user()
        if limited("2fa", 15, 10, key=str(user["id"])):
            return jsonify(error="Too many attempts. Try again in 15 minutes.", code="rate"), 429
        if not user["totp_enabled"]:
            raise ValueError("Set up two-factor sign-in first.")
        if not spent_code(user, body().get("code")):
            db.exec("INSERT INTO admin_audit(ts, admin_id, action, detail) VALUES (?,?,?,?)", (time.time(), user["id"], "2fa.fail", "Wrong two-factor code"))
            return jsonify(error="That code is not right. Wait for a new one in your app and try again.", code="bad_code"), 400
        return mfa_done(user)

    @bp.post("/auth/extend")
    @login_required
    def extend_session():
        """"Stay logged in": another full session period from now."""
        return jsonify(session_seconds_left=sessions.extend(), session_final=sessions.final())

    @bp.post("/auth/refresh")
    def refresh_tokens():
        """A new access token for the old refresh token. Does not move the end of the sign-in."""
        result = sessions.refresh()
        if result == "ended":
            return jsonify(error="Your session ended. Please log in again.", code="login"), 401
        if result == "busy":
            return jsonify(error="Already refreshed. Try again.", code="refresh_busy"), 409
        return jsonify(access_seconds_left=sessions.ACCESS_SECONDS)

    @bp.post("/auth/logout")
    def logout():
        sessions.end()
        session.clear()
        return jsonify(ok=True)

    @bp.get("/auth/me")
    def me():
        if g.token_expired:
            return signed_out()
        return jsonify(me_payload())

    @bp.post("/auth/forgot")
    def forgot():
        if not limited("forgot", 15, 5):
            accounts.request_reset(body().get("email"))
        return jsonify(ok=True)

    @bp.post("/auth/reset")
    def reset():
        if limited("reset", 15, 10):
            return jsonify(error="Too many attempts. Try again later."), 429
        accounts.reset_password(body().get("email"), body().get("code"), body().get("password"))
        return jsonify(ok=True)

    @bp.post("/auth/switch")
    @login_required
    def switch():
        wid = int(body().get("workspace_id") or 0)
        if not accounts.role_in(g.user["id"], wid):
            abort(404)
        sessions.update(ws=wid, imp=None)
        return jsonify(ok=True)

    @bp.patch("/account/profile")
    @login_required
    def profile():
        user = accounts.update_profile(g.user, body())
        return jsonify(user=accounts.public_user(user))

    @bp.post("/account/email")
    @login_required
    def email_change():
        d = body()
        new = accounts.request_email_change(g.user, d.get("email"), d.get("password"))
        return jsonify(pending_email=new)

    @bp.post("/account/email/confirm")
    @login_required
    def email_confirm():
        user = accounts.confirm_email_change(g.user, body().get("code"))
        return jsonify(user=accounts.public_user(user))

    @bp.post("/account/sessions/logout-others")
    @login_required
    def logout_others():
        sessions.update(ver=accounts.logout_others(g.user))
        return jsonify(ok=True)

    @bp.get("/account/alert-prefs")
    @login_required
    def prefs_get():
        return jsonify(prefs=accounts.get_prefs(g.user), events=[{"id": k, "label": l, "sub": sub} for k, l, sub in accounts.ALERT_EVENTS])

    @bp.put("/account/alert-prefs")
    @login_required
    def prefs_set():
        return jsonify(prefs=accounts.set_prefs(g.user, body().get("prefs") or {}))

    @bp.post("/account/password")
    @login_required
    def password():
        sessions.update(ver=accounts.change_password(g.user, body().get("current"), body().get("password")))      # this browser stays signed in
        return jsonify(ok=True)

    # ---- invitations -------------------------------------------------------
    @bp.get("/invites/<token>")
    def invite_info(token):
        return jsonify(accounts.invite_info(token))

    @bp.post("/invites/<token>/accept")
    def invite_accept(token):
        if g.token_expired:
            return signed_out()
        user, ws_id = accounts.accept_invite(token, g.user, body())
        sign_in(user, ws_id)
        return jsonify(ok=True)

    # ---- onboarding ---------------------------------------------------------
    @bp.post("/onboarding/company")
    @login_required
    def onboarding_company():
        if g.ws and g.role == "owner":
            ws = accounts.update_workspace(g.ws["id"], body())
        elif g.ws:
            raise ValueError("Your account is already set up.")
        else:
            ws = accounts.create_workspace(g.user, body())
            sessions.update(ws=ws["id"])
        return jsonify(workspace_id=ws["id"])

    def save_logo(ws_id):
        f = request.files.get("logo")
        if not f:
            raise ValueError("Choose an image to upload.")
        data = f.read(LOGO_MAX + 1)
        if len(data) > LOGO_MAX:
            raise ValueError("The logo is larger than 1.5 MB.")
        mime = next((m for sig, m in LOGO_TYPES.items() if data.startswith(sig)), None)
        if not mime:
            raise ValueError("Use a PNG, JPG or WebP image.")
        storage.put(f"logo/{ws_id}", data, mime, public=True, workspace_id=ws_id)       # a logo is a public picture: reports and emails show it
        url = f"{cfg['public_url'].rstrip('/')}/api/logos/{ws_id}?v={int(time.time())}"
        db.exec("UPDATE workspaces SET logo_url=?, logo_name=?, logo_size=? WHERE id=?", (url, (f.filename or "logo")[:80], len(data), ws_id))
        return url

    @bp.post("/onboarding/logo")
    @workspace_required
    @need("admin")
    def onboarding_logo():
        return jsonify(logo_url=save_logo(g.ws["id"]))

    @bp.delete("/onboarding/logo")
    @workspace_required
    @need("admin")
    def logo_remove():
        storage.remove(f"logo/{g.ws['id']}")
        db.exec("UPDATE workspaces SET logo_url=NULL WHERE id=?", (g.ws["id"],))
        return jsonify(ok=True)

    @bp.post("/onboarding/plan")
    @workspace_required
    @need("owner")
    def onboarding_plan():
        d = body()
        if d.get("code") and discount_limited():
            return jsonify(error="Too many tries. Wait a few minutes and try again."), 429
        try:
            if not d.get("plan"):
                return jsonify(error="Choose a plan to continue."), 400
            out = billing.checkout(cfg, g.ws, g.user, d["plan"], d.get("cycle") or "monthly", code=d.get("code"))
        except RuntimeError as e:
            return jsonify(error=str(e)), 502
        # Onboarding ends when a plan is really in place: a test-mode payment or a full discount at once, otherwise only once the
        # payment is confirmed (billing.confirm). Starting a checkout and walking away must not skip the step.
        if out.get("done"):
            db.exec("UPDATE workspaces SET onboarded=1 WHERE id=?", (g.ws["id"],))
        return jsonify(out)

    @bp.post("/account/alerts-prompted")
    @need("admin")
    def alerts_prompted():
        """The welcome dialog has been shown (and saved or skipped), so it does not open again."""
        db.exec("UPDATE workspaces SET alerts_prompted=1 WHERE id=?", (g.ws["id"],))
        return jsonify(ok=True)

    # ---- workspace ----------------------------------------------------------
    @bp.get("/account/workspace")
    @workspace_required
    def workspace_get():
        return jsonify(accounts.public_workspace(g.ws, g.role))

    @bp.patch("/account/workspace")
    @workspace_required
    @need("admin")
    def workspace_update():
        d = {k: v for k, v in body().items() if k in accounts.COMPANY_FIELDS}
        ws = accounts.update_workspace(g.ws["id"], d)
        return jsonify(accounts.public_workspace(ws, g.role))

    @bp.post("/account/workspace/delete")
    @workspace_required
    @need("owner")
    def workspace_delete():
        if g.impersonating:
            raise accounts.AuthError("Not available in a support session.", "forbidden", 403)
        if (body().get("confirm") or "").strip() != g.ws["name"]:
            raise ValueError("Type the workspace name exactly to confirm.")
        accounts.delete_workspace(g.ws["id"])
        sessions.update(ws=None)
        return jsonify(ok=True)

    @bp.post("/account/logo")
    @workspace_required
    @need("admin")
    def account_logo():
        return jsonify(logo_url=save_logo(g.ws["id"]))

    # ---- team ---------------------------------------------------------------
    @bp.get("/team")
    @workspace_required
    @need("admin")
    def team():
        return jsonify(**accounts.team(g.ws["id"]), plan=accounts.public_workspace(g.ws, g.role)["plan"],
                       usage=plans.usage(g.ws["id"]), role=g.role)

    @bp.post("/team/invites")
    @workspace_required
    @need("admin")
    def team_invite():
        if limited("invite", 60, 20, key=str(g.ws["id"])):
            return jsonify(error="You have sent many invitations. Try again in an hour.", code="rate"), 429
        accounts.invite(g.ws, g.user, body().get("email"), body().get("role") or "member", body().get("site_ids"))
        return jsonify(accounts.team(g.ws["id"])), 201

    @bp.post("/team/invites/<int:invite_id>/resend")
    @workspace_required
    @need("admin")
    def team_resend(invite_id):
        if limited("invite", 60, 20, key=str(g.ws["id"])):
            return jsonify(error="You have sent many invitations. Try again in an hour.", code="rate"), 429
        accounts.resend_invite(g.ws, g.user, invite_id)
        return jsonify(ok=True)

    @bp.delete("/team/invites/<int:invite_id>")
    @workspace_required
    @need("admin")
    def team_cancel(invite_id):
        accounts.cancel_invite(g.ws["id"], invite_id)
        return jsonify(ok=True)

    @bp.patch("/team/members/<int:user_id>")
    @workspace_required
    @need("admin")
    def team_role(user_id):
        accounts.set_role(g.ws, g.role, user_id, body().get("role"), body().get("site_ids") if "site_ids" in body() else False)
        return jsonify(ok=True)

    @bp.delete("/team/members/<int:user_id>")
    @workspace_required
    def team_remove(user_id):
        if user_id != g.user["id"] and accounts.RANK[g.role] < accounts.RANK["admin"]:
            return jsonify(error="You don't have permission to do that.", code="forbidden"), 403
        if user_id == g.user["id"]:
            if g.role == "owner":
                raise ValueError("The owner can't leave. Transfer ownership first or contact support.")
            db.exec("DELETE FROM memberships WHERE workspace_id=? AND user_id=?", (g.ws["id"], user_id))
            sessions.update(ws=None)
        else:
            accounts.remove_member(g.ws, g.role, user_id)
        return jsonify(ok=True)

    # ---- billing ------------------------------------------------------------
    @bp.get("/billing")
    @workspace_required
    @need("admin")
    def billing_info():
        ws = g.ws
        used = db.q1("""SELECT COALESCE(SUM(i.size),0) n FROM invoices i JOIN subscriptions s ON s.id=i.subscription_id
                        WHERE s.workspace_id=?""", (ws["id"],))["n"]
        last = db.q1("SELECT method FROM payments WHERE workspace_id=? AND status='success' AND kind IN ('subscription','renewal','retry') ORDER BY paid DESC LIMIT 1", (ws["id"],))
        return jsonify(workspace=accounts.public_workspace(ws, g.role), catalogue=plans.public(ws["currency"]),
                       payments=billing.history(ws["id"]), invoices=billing.invoices(ws["id"]), bundles=[],
                       card=ws["paystack_card"], last_method=last["method"] if last else None, comped=ws["comped"],
                       storage={"used_mb": round(used / 1048576, 1), "limit_mb": plans.limits(ws)["storage_mb"]},
                       test_mode=billing.test_mode(), grace_days=billing.GRACE_DAYS)

    @bp.post("/billing/checkout")
    @workspace_required
    @need("owner")
    def billing_checkout():
        d = body()
        if d.get("code") and discount_limited():
            return jsonify(error="Too many tries. Wait a few minutes and try again."), 429
        try:
            return jsonify(billing.checkout(cfg, g.ws, g.user, d.get("plan"), d.get("cycle") or "monthly", code=d.get("code")))
        except RuntimeError as e:
            return jsonify(error=str(e)), 502

    @bp.post("/billing/discount")
    @workspace_required
    @need("owner")
    def billing_discount():
        """Check a discount code for a plan before paying: what it takes off and what is left to pay."""
        if discount_limited():
            return jsonify(error="Too many tries. Wait a few minutes and try again."), 429
        d = body()
        cycle = d.get("cycle") or "monthly"
        plan, price = billing.quote(d.get("plan"), cycle, g.ws["currency"])
        row, off = discounts.check(d.get("code"), g.ws, plan["id"], cycle, price, g.ws["currency"])
        return jsonify(ok=True, code=row["code"], discount=off, total=round(price - off, 2), currency=g.ws["currency"],
                       label=discounts.describe(row), duration=discounts.duration_text(row))

    @bp.post("/billing/ai-topup")
    @workspace_required
    @need("owner")
    def billing_ai():
        try:
            return jsonify(billing.checkout_ai(cfg, g.ws, g.user, body().get("credits")))
        except RuntimeError as e:
            return jsonify(error=str(e)), 502

    @bp.get("/billing/invoices/<reference>.pdf")
    @workspace_required
    @need("admin")
    def billing_invoice(reference):
        html_text, number = billing.invoice_html(g.ws, reference)
        if not html_text:
            abort(404)
        import tempfile
        from . import report
        with tempfile.TemporaryDirectory() as tmp:
            hp = os.path.join(tmp, "invoice.html")
            open(hp, "w").write(html_text)
            try:
                pdf = report.to_pdf(hp, os.path.join(tmp, "invoice.pdf"))
                data = open(pdf, "rb").read()
            except Exception as e:           # no headless browser on this server: serve the printable page instead
                log.warning("Invoice PDF unavailable (%s)", e)
                return Response(html_text, mimetype="text/html")
        return Response(data, mimetype="application/pdf", headers={"Content-Disposition": f'attachment; filename="{number}.pdf"'})

    @bp.get("/billing/verify")
    @workspace_required
    def billing_verify():
        ref = request.args.get("reference", "")
        pay = db.q1("SELECT * FROM payments WHERE reference=? AND workspace_id=?", (ref, g.ws["id"]))
        if not pay:
            abort(404)
        try:
            pay = billing.confirm(cfg, ref)
        except RuntimeError as e:
            return jsonify(error=str(e)), 502
        return jsonify(status=pay["status"], plan=pay["plan_id"])

    @bp.post("/billing/cancel")
    @workspace_required
    @need("owner")
    def billing_cancel():
        billing.cancel(cfg, g.ws)
        return jsonify(ok=True)

    @bp.post("/billing/webhook")
    def billing_webhook():
        ok = billing.webhook(cfg, request.get_data(), request.headers.get("x-paystack-signature"))
        return ("", 200) if ok else ("", 401)

    return bp
