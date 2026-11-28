"""
Módulo de suscripciones de alertas por correo electrónico (multi-usuario).
Persistencia en SQLite (data/email_subscriptions.db) con verificación por token,
cooldown anti-spam y soporte para SMTP estándar o Resend API (HTTPS).
"""

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr

import requests

log = logging.getLogger("email_alerts")

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
SEVERITY_ORDER = {"PREVENTIVA": 1, "ADVERTENCIA": 2, "CRITICO": 3}
COOLDOWN_SECONDS = int(os.environ.get("DGA_EMAIL_COOLDOWN", "1800"))  # 30 min por defecto


class EmailAlertManager:
    def __init__(self, db_path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        with self._lock, self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT UNIQUE NOT NULL,
                    stations_json TEXT NOT NULL,
                    levels_json TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0,
                    paused INTEGER NOT NULL DEFAULT 0,
                    token TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            try:
                conn.execute("ALTER TABLE subscriptions ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notification_log (
                    email TEXT NOT NULL,
                    codigo TEXT NOT NULL,
                    last_sent_ts REAL NOT NULL,
                    last_level TEXT NOT NULL,
                    PRIMARY KEY (email, codigo)
                )
            """)
            conn.commit()

    def _key_path(self):
        return os.path.join(os.path.dirname(self.db_path), ".email_key")

    def _config_path(self):
        return os.path.join(os.path.dirname(self.db_path), "email_config.json")

    def _load_or_create_key(self):
        kp = self._key_path()
        if os.path.exists(kp):
            with open(kp, "rb") as f:
                raw = f.read().strip()
            if len(raw) >= 32:
                return raw
        key = secrets.token_bytes(32)
        with open(kp, "wb") as f:
            f.write(key)
        return key

    def _encrypt_secret(self, plaintext):
        key = self._load_or_create_key()
        nonce = secrets.token_bytes(16)
        data = plaintext.encode("utf-8")
        stream = hashlib.pbkdf2_hmac("sha256", key, nonce, 10000, dklen=len(data))
        cipher = bytes(a ^ b for a, b in zip(data, stream))
        mac = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
        return base64.b64encode(nonce + mac + cipher).decode("ascii")

    def _decrypt_secret(self, token_b64):
        try:
            raw = base64.b64decode(token_b64.encode("ascii"))
            if len(raw) < 48:
                return ""
            nonce, mac, cipher = raw[:16], raw[16:48], raw[48:]
            key = self._load_or_create_key()
            expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
            if not hmac.compare_digest(mac, expected):
                return ""
            stream = hashlib.pbkdf2_hmac("sha256", key, nonce, 10000, dklen=len(cipher))
            return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
        except Exception:
            return ""

    def save_smtp_config(self, host, port, user, password, from_addr=None):
        cfg = {
            "smtp_host": host,
            "smtp_port": int(port),
            "smtp_user": user,
            "smtp_pass_enc": self._encrypt_secret(password),
            "smtp_from": from_addr or user,
        }
        with open(self._config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)

    def _get_smtp_config(self):
        host = os.environ.get("SMTP_HOST", "").strip()
        user = os.environ.get("SMTP_USER", "").strip()
        pw = os.environ.get("SMTP_PASS", "").strip()
        port = int(os.environ.get("SMTP_PORT", "587"))
        from_addr = os.environ.get("SMTP_FROM", user).strip()
        if host and user and pw:
            return host, port, user, pw, from_addr
        cp = self._config_path()
        if os.path.exists(cp):
            try:
                with open(cp, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                dec = self._decrypt_secret(cfg.get("smtp_pass_enc", ""))
                if cfg.get("smtp_host") and cfg.get("smtp_user") and dec:
                    return (
                        cfg["smtp_host"],
                        int(cfg.get("smtp_port", 587)),
                        cfg["smtp_user"],
                        dec,
                        cfg.get("smtp_from") or cfg["smtp_user"],
                    )
            except Exception as e:
                log.warning("Error leyendo email_config.json: %s", e)
        return "", 587, "", "", ""

    def is_configured(self):
        has_resend = bool(os.environ.get("RESEND_API_KEY", "").strip())
        host, _, user, pw, _ = self._get_smtp_config()
        return has_resend or bool(host and user and pw)

    def subscribe(self, email, stations, levels, base_url=""):
        email = (email or "").strip().lower()
        if not EMAIL_RE.match(email) or len(email) > 120:
            return False, "Correo electrónico inválido.", False
        if not stations:
            return False, "Selecciona al menos un río o estación.", False
        valid_levels = [lv for lv in levels if lv in SEVERITY_ORDER]
        if not valid_levels:
            return False, "Selecciona al menos un nivel de alerta.", False

        now_ts = time.time()
        token = secrets.token_urlsafe(24)
        # Si no hay proveedor de correo configurado, se activa en modo local para pruebas
        require_verify = self.is_configured() and os.environ.get("DGA_EMAIL_REQUIRE_VERIFY", "1") != "0"
        verified_val = 0 if require_verify else 1

        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT id, token, verified FROM subscriptions WHERE email = ?", (email,)).fetchone()
            if row:
                token = row["token"]
                if not require_verify:
                    verified_val = 1
                else:
                    verified_val = row["verified"]
                conn.execute(
                    """UPDATE subscriptions
                       SET stations_json = ?, levels_json = ?, verified = ?, updated_at = ?
                       WHERE email = ?""",
                    (json.dumps(stations), json.dumps(valid_levels), verified_val, now_ts, email),
                )
            else:
                conn.execute(
                    """INSERT INTO subscriptions (email, stations_json, levels_json, verified, token, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (email, json.dumps(stations), json.dumps(valid_levels), verified_val, token, now_ts, now_ts),
                )
            conn.commit()

        if require_verify and verified_val == 0:
            confirm_url = f"{base_url.rstrip('/')}/api/suscripciones/confirmar?token={token}"
            unsub_url = f"{base_url.rstrip('/')}/api/suscripciones/baja?token={token}"
            subject = "Confirma tu alerta hidrológica - DGA Water Monitor"
            body = (
                f"Has configurado alertas para {len(stations)} estación(es) en DGA Water Monitor.\n\n"
                f"Para activar las notificaciones, haz clic en el siguiente enlace:\n{confirm_url}\n\n"
                f"Si no solicitaste esto, ignora este correo o date de baja aquí:\n{unsub_url}\n"
            )
            html_confirm = self._build_confirm_html(email, len(stations), confirm_url, unsub_url)
            sent = self._send_email(email, subject, body, html_body=html_confirm)
            if sent:
                return True, f"Revisa {email} para confirmar tu suscripción.", True
            return True, f"Suscripción guardada para {email} (pendiente de envío de confirmación).", True

        return True, f"✓ Alertas activadas para {email} ({len(stations)} estaciones).", False

    def confirm_token(self, token):
        if not token or len(token) < 16:
            return False, "Token inválido."
        with self._lock, self._conn() as conn:
            cur = conn.execute("UPDATE subscriptions SET verified = 1, updated_at = ? WHERE token = ?", (time.time(), token))
            conn.commit()
            if cur.rowcount == 0:
                return False, "Suscripción no encontrada o token expirado."
        return True, "Tu correo ha sido confirmado. Recibirás alertas en tiempo real."

    def unsubscribe_token(self, token):
        if not token or len(token) < 16:
            return False, "Token inválido."
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM subscriptions WHERE token = ?", (token,))
            conn.commit()
            if cur.rowcount == 0:
                return False, "Suscripción no encontrada."
        return True, "Tu suscripción de alertas por correo ha sido cancelada."

    def get_subscription(self, email):
        email = (email or "").strip().lower()
        if not EMAIL_RE.match(email):
            return {"exists": False}
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT stations_json, levels_json, verified, paused FROM subscriptions WHERE email = ?",
                (email,),
            ).fetchone()
        if not row:
            return {"exists": False}
        try:
            stations = json.loads(row["stations_json"])
            levels = json.loads(row["levels_json"])
        except Exception:
            stations, levels = [], []
        return {
            "exists": True,
            "stations": stations,
            "levels": levels,
            "verified": bool(row["verified"]),
            "paused": bool(row["paused"]),
        }

    def set_paused(self, email, paused):
        email = (email or "").strip().lower()
        if not EMAIL_RE.match(email):
            return False, "Correo inválido."
        val = 1 if paused else 0
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE subscriptions SET paused = ?, updated_at = ? WHERE email = ?",
                (val, time.time(), email),
            )
            conn.commit()
            if cur.rowcount == 0:
                return False, "No existe una suscripción para ese correo."
        return True, ("⏸ Alertas pausadas." if paused else "▶ Alertas reanudadas.")

    def deactivate(self, email):
        email = (email or "").strip().lower()
        if not EMAIL_RE.match(email):
            return False, "Correo inválido."
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM subscriptions WHERE email = ?", (email,))
            conn.execute("DELETE FROM notification_log WHERE email = ?", (email,))
            conn.commit()
            if cur.rowcount == 0:
                return False, "No existe una suscripción para ese correo."
        return True, "✓ Alertas desactivadas. No recibirás más correos."

    def process_alerts(self, alertas):
        """Evalúa alertas activas y envía correos a suscriptores respetando el cooldown."""
        if not alertas or not self.is_configured():
            return
        alert_by_code = {}
        for a in alertas:
            cod = str(a.get("codigo") or "").strip()
            if cod:
                alert_by_code[cod] = a
        if not alert_by_code:
            return

        with self._lock, self._conn() as conn:
            subs = conn.execute("SELECT email, stations_json, levels_json, token FROM subscriptions WHERE verified = 1 AND paused = 0").fetchall()

        if not subs:
            return

        now_ts = time.time()
        for sub in subs:
            email = sub["email"]
            try:
                stations = json.loads(sub["stations_json"])
                levels = set(json.loads(sub["levels_json"]))
            except Exception:
                continue

            to_notify = []
            for cod in stations:
                al = alert_by_code.get(cod)
                if not al:
                    continue
                lvl = al.get("nivel_alerta")
                if lvl not in levels:
                    continue
                if self._should_notify(email, cod, lvl, now_ts):
                    to_notify.append(al)

            if to_notify:
                threading.Thread(
                    target=self._dispatch_alert_email,
                    args=(email, to_notify, sub["token"], now_ts),
                    daemon=True,
                ).start()

    def _should_notify(self, email, codigo, nivel, now_ts):
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT last_sent_ts, last_level FROM notification_log WHERE email = ? AND codigo = ?",
                (email, codigo),
            ).fetchone()
            if not row:
                return True
            elapsed = now_ts - row["last_sent_ts"]
            escalated = SEVERITY_ORDER.get(nivel, 0) > SEVERITY_ORDER.get(row["last_level"], 0)
            return elapsed >= COOLDOWN_SECONDS or escalated

    def _mark_notified(self, email, alertas, now_ts):
        with self._lock, self._conn() as conn:
            for al in alertas:
                cod = str(al.get("codigo") or "")
                lvl = str(al.get("nivel_alerta") or "")
                conn.execute(
                    """INSERT INTO notification_log (email, codigo, last_sent_ts, last_level)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(email, codigo) DO UPDATE SET last_sent_ts = excluded.last_sent_ts, last_level = excluded.last_level""",
                    (email, cod, now_ts, lvl),
                )
            conn.commit()

    def _dispatch_alert_email(self, email, alertas, token, now_ts):
        ordenadas = sorted(alertas, key=lambda a: -SEVERITY_ORDER.get(a.get("nivel_alerta"), 0))
        primera = ordenadas[0]
        nivel_map = {"CRITICO": "CRÍTICA", "ADVERTENCIA": "ADVERTENCIA", "PREVENTIVA": "PREVENTIVA"}
        p_nombre = primera.get("nombre") or primera.get("codigo") or "Estación DGA"
        p_nivel = nivel_map.get(primera.get("nivel_alerta"), primera.get("nivel_alerta") or "ALERTA")
        if len(ordenadas) == 1:
            subject = f"[DGA Alerta {p_nivel}] {p_nombre}"
        else:
            subject = f"[DGA Alerta {p_nivel}] {p_nombre} (+{len(ordenadas) - 1} más)"

        lines = ["Se han detectado alertas activas en tus estaciones monitoreadas (DGA Water Monitor):\n"]
        for al in ordenadas:
            nombre = al.get("nombre") or al.get("codigo")
            comuna = al.get("comuna") or ""
            region = al.get("region_nombre") or ""
            ubic = f" [{comuna}, {region}]" if (comuna or region) else ""
            lvl = nivel_map.get(al.get("nivel_alerta"), al.get("nivel_alerta"))
            val = al.get("valor_actual")
            umb = al.get("umbral")
            uni = al.get("unidad") or "m"
            fecha = al.get("fecha") or ""
            lines.append(f"• [{lvl}] {nombre}{ubic} ({al.get('codigo')}): {val} {uni} (umbral {umb} {uni}) - {fecha}")
        lines.append(f"\nPara cancelar estas alertas, usa tu token de baja: {token}")

        html_body = self._build_alert_html(ordenadas, token)
        if self._send_email(email, subject, "\n".join(lines), html_body=html_body):
            self._mark_notified(email, ordenadas, now_ts)

    @staticmethod
    def _build_confirm_html(email, count, confirm_url, unsub_url):
        c_url = html.escape(confirm_url)
        u_url = html.escape(unsub_url)
        em = html.escape(email)
        return f"""<!DOCTYPE html>
<html lang="es">
<body style="margin:0;padding:24px;background:#070b12;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#e2e8f0;">
  <div style="max-width:560px;margin:0 auto;background:#0b1220;border:1px solid #1e293b;border-radius:12px;overflow:hidden;">
    <div style="padding:18px 22px;border-bottom:1px solid #1e293b;background:linear-gradient(135deg,rgba(56,189,248,0.12),#0b1220 60%);">
      <div style="font-size:11px;letter-spacing:0.08em;color:#38bdf8;font-weight:700;text-transform:uppercase;">DGA Water Monitor · Suscripción de Alertas</div>
      <h2 style="margin:4px 0 0 0;font-size:18px;color:#f8fafc;">Confirma tu correo electrónico</h2>
    </div>
    <div style="padding:22px;">
      <p style="font-size:14px;color:#cbd5e1;line-height:1.55;margin:0 0 14px 0;">
        Has configurado alertas hidrológicas en tiempo real para <strong style="color:#f8fafc;">{count} estación(es)</strong> asociadas al correo <strong style="color:#38bdf8;">{em}</strong>.
      </p>
      <div style="text-align:center;margin:22px 0;">
        <a href="{c_url}" style="display:inline-block;background:#0284c7;color:#ffffff;text-decoration:none;font-weight:700;font-size:14px;padding:11px 24px;border-radius:999px;border:1px solid #38bdf8;">
          &#10003; Confirmar y activar alertas
        </a>
      </div>
      <p style="font-size:11.5px;color:#64748b;line-height:1.5;margin:0;">
        Si no solicitaste esta suscripción, puedes ignorar este mensaje o <a href="{u_url}" style="color:#94a3b8;">cancelarla aquí</a>.
      </p>
    </div>
  </div>
</body>
</html>"""

    @staticmethod
    def _build_alert_html(alertas, token):
        color_map = {
            "CRITICO": ("#ef4444", "rgba(239,68,68,0.14)", "#2b121b", "CRÍTICO"),
            "ADVERTENCIA": ("#f59e0b", "rgba(245,158,11,0.14)", "#261d0d", "ADVERTENCIA"),
            "PREVENTIVA": ("#38bdf8", "rgba(56,189,248,0.14)", "#0e2233", "PREVENTIVA"),
        }
        cards_html = []
        for al in alertas:
            lvl_raw = al.get("nivel_alerta") or "PREVENTIVA"
            accent, bg_glow, bg_badge, lvl_txt = color_map.get(lvl_raw, ("#38bdf8", "rgba(56,189,248,0.14)", "#0e2233", lvl_raw))
            nombre = html.escape(str(al.get("nombre") or al.get("codigo") or ""))
            comuna = html.escape(str(al.get("comuna") or ""))
            region = html.escape(str(al.get("region_nombre") or ""))
            ubic_parts = [p for p in (comuna, region) if p]
            ubic_html = f'<div style="font-size:11.5px;color:#94a3b8;margin-bottom:6px;">&#128205; {" · ".join(ubic_parts)}</div>' if ubic_parts else ""
            fuente = html.escape(str(al.get("fuente") or "DGA OFICIAL").upper())
            sinc = str(al.get("sincronizado") or "")
            sinc_hora = html.escape(sinc.split(" ")[1][:8] if " " in sinc else sinc)
            sinc_txt = f" · SINC: {sinc_hora}" if sinc_hora else ""
            val = al.get("valor_actual") if al.get("valor_actual") is not None else al.get("valor")
            umb = al.get("umbral")
            uni = al.get("unidad") or "m"
            fecha_raw = str(al.get("fecha") or "--")
            # Normalizar YYYY-MM-DD HH:MM:SS -> DD/MM/YYYY HH:MM
            if len(fecha_raw) >= 16 and fecha_raw[4] == "-" and fecha_raw[7] == "-":
                fecha_fmt = f"{fecha_raw[8:10]}/{fecha_raw[5:7]}/{fecha_raw[0:4]} {fecha_raw[11:16]}"
            else:
                fecha_fmt = fecha_raw
            fecha = html.escape(fecha_fmt)
            mensaje_raw = al.get("mensaje") or f"Valor medido {val} supera el umbral oficial {umb}."
            mensaje_esc = html.escape(str(mensaje_raw))
            mensaje = re.sub(
                r"(valor medido\s+[\d.,]+)",
                rf'<strong style="color:#ffffff;background:{bg_badge};padding:1px 6px;border-radius:4px;">\1</strong>',
                mensaje_esc,
                flags=re.IGNORECASE,
            )
            umb_str = html.escape(str(umb if umb is not None else "--").replace(".", ","))
            uni_str = html.escape(str(uni))

            cards_html.append(f"""
            <div style="background:linear-gradient(135deg,{bg_glow},#0b1220 55%);border:1px solid {accent};border-left:4px solid {accent};border-radius:10px;padding:14px 16px;margin-bottom:14px;">
              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:4px;">
                <tr>
                  <td style="font-size:15px;font-weight:700;color:#f8fafc;vertical-align:middle;">{nombre}</td>
                  <td align="right" style="vertical-align:middle;">
                    <span style="display:inline-block;background:{bg_badge};color:{accent};border:1px solid {accent};border-radius:6px;padding:2px 9px;font-size:10px;font-weight:700;letter-spacing:0.05em;">{lvl_txt}</span>
                  </td>
                </tr>
              </table>
              <div style="font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.04em;margin-bottom:6px;">{fuente}{sinc_txt}</div>
              {ubic_html}
              <div style="font-size:13px;color:#cbd5e1;line-height:1.45;margin-bottom:10px;">{mensaje}</div>
              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:11.5px;color:#64748b;">
                <tr>
                  <td>&#128207; Umbral: <strong style="color:#94a3b8;">{umb_str} {uni_str}</strong></td>
                  <td align="right">&#128225; Medición: <strong style="color:#94a3b8;">{fecha}</strong></td>
                </tr>
              </table>
            </div>""")

        return f"""<!DOCTYPE html>
<html lang="es">
<body style="margin:0;padding:24px;background:#070b12;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#e2e8f0;">
  <div style="max-width:600px;margin:0 auto;background:#0b1220;border:1px solid #1e293b;border-radius:12px;overflow:hidden;">
    <div style="padding:18px 22px;border-bottom:1px solid #1e293b;background:linear-gradient(135deg,#0b1220,#0f172a);">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="vertical-align:middle;">
            <div style="font-size:11px;letter-spacing:0.08em;color:#38bdf8;font-weight:700;text-transform:uppercase;">DGA Water Monitor · Telemetría en Tiempo Real</div>
            <h2 style="margin:4px 0 0 0;font-size:18px;color:#f8fafc;">Reporte de Alertas Hidrológicas</h2>
          </td>
          <td align="right" style="vertical-align:middle;width:44px;">
            <img src="cid:dga_logo" width="38" height="38" alt="DGA" style="display:block;border:0;">
          </td>
        </tr>
      </table>
    </div>
    <div style="padding:20px 22px;">
      {''.join(cards_html)}
      <p style="font-size:11px;color:#64748b;margin-top:16px;line-height:1.5;">
        Aviso informativo basado en datos públicos de la Dirección General de Aguas (DGA). No reemplaza las alertas oficiales de SENAPRED.
      </p>
      <p style="font-size:11px;color:#64748b;margin-top:8px;line-height:1.5;">
        Si no solicitaste esta suscripción, puedes ignorar este mensaje o <a href="{html.escape(os.environ.get('DGA_PUBLIC_URL', 'http://127.0.0.1:5000').rstrip('/'))}/api/suscripciones/baja?token={html.escape(token)}" style="color:#38bdf8;text-decoration:underline;">cancelarla aquí</a>.
      </p>
    </div>
    <div style="padding:12px 22px;background:#070b12;border-top:1px solid #1e293b;font-size:11px;color:#64748b;text-align:center;">
      Token de gestión / baja: <code style="color:#94a3b8;">{html.escape(token)}</code>
    </div>
  </div>
</body>
</html>"""

    def _send_email(self, to_email, subject, body, html_body=None):
        resend_key = os.environ.get("RESEND_API_KEY", "").strip()
        from_addr = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", "alertas@dga-monitor.local")).strip()
        if resend_key:
            try:
                payload = {"from": from_addr, "to": [to_email], "subject": subject, "text": body}
                if html_body:
                    payload["html"] = html_body
                r = requests.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=10,
                )
                if r.status_code in (200, 201, 202):
                    return True
                log.warning("Resend error %s: %s", r.status_code, r.text[:200])
            except Exception as e:
                log.warning("Error enviando vía Resend: %s", e)

        smtp_host, smtp_port, smtp_user, smtp_pass, cfg_from = self._get_smtp_config()
        if smtp_host and smtp_user:
            try:
                sender_email = cfg_from or from_addr
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = formataddr(("Alerta Ríos", sender_email))
                msg["To"] = to_email
                msg.set_content(body)
                if html_body:
                    msg.add_alternative(html_body, subtype="html")
                    logo_png = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "logo.png")
                    if "cid:dga_logo" in html_body and os.path.exists(logo_png):
                        with open(logo_png, "rb") as lf:
                            msg.get_payload()[1].add_related(lf.read(), maintype="image", subtype="png", cid="dga_logo")
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as srv:
                    srv.starttls()
                    if smtp_pass:
                        srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
                return True
            except Exception as e:
                log.warning("Error enviando vía SMTP: %s", e)
        return False
