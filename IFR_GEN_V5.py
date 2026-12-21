"""
A simple web application.
"""
# WARNING START: do not change the following two lines of code.
from flask import Flask, render_template

app = Flask(__name__)
# WARNING END: do not change the previous two lines of code.


@app.route("/")
def index():
    return render_template("index.html")

import os
import json
import time
import secrets
import sqlite3
import threading
import re

from pathlib import Path
from urllib.parse import urlencode

import requests
import websocket

from flask import (
    Flask, request, session,
    redirect, jsonify, abort
)

# ==========================================
# CONFIGURATION
# ==========================================

CLIENT_ID = "1583503917323386982"

CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "").strip()

print("DISCORD SECRET CONFIGURED:", bool(CLIENT_SECRET), flush=True)

REDIRECT_URI = "https://atc24-clearance-studio.onrender.com/callback"

# Add confirmed airport-to-Centre mappings here.
AIRPORT_CENTRE = {
    "IPPH": "IPCC"
}

app = Flask(__name__)

app.secret_key = (
    os.environ.get("FLASK_SECRET_KEY")
    or secrets.token_hex(32)
)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=False
)

DATABASE = str(
    Path(__file__).with_name("clearance_studio.db")
)

data_lock = threading.Lock()

flightplans = {}
controllers = []
atis_data = []
occupied_codes = set()
api_connected = False

# ==========================================
# DATABASE
# ==========================================

def get_database():

    db = sqlite3.connect(
        DATABASE,
        timeout=10
    )

    db.execute("""
        CREATE TABLE IF NOT EXISTS preferences (
            discord_id TEXT PRIMARY KEY,
            template TEXT,
            colour TEXT
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS squawks (
            flight TEXT PRIMARY KEY,
            code TEXT UNIQUE NOT NULL
        )
    """)

    return db


def current_user():
    return session.get("user")


def require_login():

    if not current_user():
        abort(401)


def require_csrf():

    if request.headers.get(
        "X-CSRF-Token"
    ) != session.get("csrf"):
        abort(403)


# ==========================================
# DISCORD LOGIN
# ==========================================

@app.route("/login")
def login():

    global CLIENT_SECRET

    CLIENT_SECRET = os.environ.get(
        "DISCORD_CLIENT_SECRET", ""
    ).strip()

    if not CLIENT_SECRET:
        return "TEST 2026: SECRET MISSING", 503


    state = secrets.token_urlsafe(32)

    session["oauth_state"] = state

    parameters = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state
    }

    return redirect(
        "https://discord.com/oauth2/authorize?"
        + urlencode(parameters)
    )


@app.route("/callback")
def callback():

    expected = session.pop(
        "oauth_state",
        None
    )

    received = request.args.get(
        "state",
        ""
    )

    if not expected:
        abort(400)

    if not secrets.compare_digest(
        expected,
        received
    ):
        abort(400)

    code = request.args.get("code")

    if not code:
        return "Discord login cancelled.", 400

    try:

        response = requests.post(
            "https://discord.com/api/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI
            },
            timeout=12
        )

        response.raise_for_status()

        token = response.json()["access_token"]

        response = requests.get(
            "https://discord.com/api/users/@me",
            headers={
                "Authorization": "Bearer " + token
            },
            timeout=12
        )

        response.raise_for_status()

        profile = response.json()

        discord_id = str(profile["id"])

    except (
        requests.RequestException,
        KeyError,
        ValueError
    ):

        return "Discord authentication failed.", 400

    session.clear()

    session["user"] = {
        "id": discord_id,
        "name": (
            profile.get("global_name")
            or profile.get("username")
            or "Controller"
        )
    }

    session["csrf"] = secrets.token_urlsafe(32)

    return redirect("/")


@app.route("/logout", methods=["POST"])
def logout():

    if not current_user():
        abort(403)

    if request.form.get("csrf") != session.get("csrf"):
        abort(403)

    session.clear()

    return redirect("/")


# ==========================================
# ACCOUNT PREFERENCES
# ==========================================

@app.route(
    "/api/preferences",
    methods=["GET", "POST"]
)
def preferences():

    require_login()

    db = get_database()

    try:

        if request.method == "GET":

            row = db.execute(
                "SELECT template, colour "
                "FROM preferences "
                "WHERE discord_id=?",
                (current_user()["id"],)
            ).fetchone()

            return jsonify({
                "template": row[0] if row else None,
                "colour": row[1] if row else "#ff902b"
            })

        require_csrf()

        data = request.get_json(
            silent=True
        ) or {}

        template = data.get("template")
        colour = data.get("colour")

        if not isinstance(template, str):
            abort(400)

        if len(template) > 6000:
            abort(400)

        if not isinstance(colour, str):
            abort(400)

        if not re.fullmatch(
            r"#[0-9a-fA-F]{6}",
            colour
        ):
            abort(400)

        db.execute("""
            INSERT OR REPLACE INTO preferences
            (discord_id, template, colour)
            VALUES (?, ?, ?)
        """, (
            current_user()["id"],
            template,
            colour
        ))

        db.commit()

        return jsonify({"saved": True})

    finally:
        db.close()


# ==========================================
# SQUAWK GENERATOR
# ==========================================

# Squawks contain four octal digits: 0-7.
# This generator checks codes assigned locally
# and any recognised squawks from live data.
#
# IMPORTANT:
# The 24data documentation does not provide
# a guaranteed complete list of active codes.
# Therefore global uniqueness is not guaranteed.

def valid_squawk(value):

    code = str(value or "").zfill(4)

    if re.fullmatch(r"[0-7]{4}", code):
        return code

    return None


def scan_squawks(data, result):

    if isinstance(data, list):

        for item in data:
            scan_squawks(item, result)

    elif isinstance(data, dict):

        for key, value in data.items():

            if key.lower() in (
                "squawk",
                "squawkcode",
                "transpondercode",
                "transponder",
                "xpdr"
            ):

                code = valid_squawk(value)

                if code:
                    result.add(code)

            elif isinstance(value, (dict, list)):

                scan_squawks(value, result)


@app.route("/api/squawk", methods=["POST"])
def generate_squawk():

    require_login()
    require_csrf()

    data = request.get_json(
        silent=True
    ) or {}

    flight = data.get("flight")
    regenerate = bool(data.get("regenerate"))

    if not isinstance(flight, str):
        abort(400)

    if not flight or len(flight) > 180:
        abort(400)

    with data_lock:

        if flight not in flightplans:
            abort(404)

        occupied = set(occupied_codes)

    db = get_database()

    try:

        db.execute("BEGIN IMMEDIATE")

        existing = db.execute(
            "SELECT code FROM squawks WHERE flight=?",
            (flight,)
        ).fetchone()

        if existing and not regenerate:

            return jsonify({
                "code": existing[0],
                "message": "Existing local assignment"
            })

        used = {
            row[0]
            for row in db.execute(
                "SELECT code FROM squawks"
            )
        }

        reserved = {
            "0000",
            "1000",
            "1200",
            "2000",
            "7000",
            "7500",
            "7600",
            "7700",
            "7777"
        }

        old_code = existing[0] if existing else None

        available = []

        for number in range(0o1000, 0o7000):

            code = format(number, "04o")

            if code in reserved:
                continue

            if code in used:
                continue

            if code in occupied:
                continue

            if code == old_code:
                continue

            available.append(code)

        if not available:

            db.rollback()

            return jsonify({
                "error": "No available codes"
            }), 409

        code = secrets.choice(available)

        db.execute("""
            INSERT OR REPLACE INTO squawks
            (flight, code)
            VALUES (?, ?)
        """, (
            flight,
            code
        ))

        db.commit()

        return jsonify({
            "code": code,
            "message": (
                "Checked against local assignments "
                "and available live data. "
                "Verify before issuing."
            )
        })

    except Exception:

        db.rollback()
        raise

    finally:

        db.close()


# ==========================================
# ATC24 API
# ==========================================

def handle_message(message):

    global controllers
    global atis_data
    global occupied_codes

    try:

        event = json.loads(message)

        event_type = event.get("t")
        data = event.get("d")

    except (ValueError, AttributeError):
        return

    with data_lock:

        if event_type == "FLIGHT_PLAN":

            plans = (
                data
                if isinstance(data, list)
                else [data]
            )

            for plan in plans:

                if not isinstance(plan, dict):
                    continue

                if not plan.get("callsign"):
                    continue

                if not plan.get("departing"):
                    continue

                key = (
                    str(plan.get("robloxName", ""))
                    + ":"
                    + str(plan["callsign"])
                )

                saved = dict(plan)

                saved["_id"] = key
                saved["_received"] = time.time()

                flightplans[key] = saved

        elif event_type == "CONTROLLERS":

            if isinstance(data, list):
                controllers = data

        elif event_type == "ATIS":

            if isinstance(data, dict):

                airport = data.get("airport")

                if airport:

                    atis_data = [
                        item for item in atis_data
                        if item.get("airport") != airport
                    ]

                    atis_data.append(data)

        elif event_type == "ACFT_DATA":

            found = set()

            scan_squawks(data, found)

            occupied_codes = found


def websocket_worker():

    global api_connected

    def opened(ws):

        global api_connected

        api_connected = True

        print("24data connected!")

    def closed(ws, *args):

        global api_connected

        api_connected = False

    def errored(ws, error):

        print("WebSocket error:", error)

    while True:

        try:

            ws = websocket.WebSocketApp(
                "wss://24data.ptfs.app/wss",
                on_open=opened,
                on_close=closed,
                on_error=errored,
                on_message=lambda ws, msg:
                    handle_message(msg)
            )

            ws.run_forever(
                suppress_origin=True,
                ping_interval=30,
                ping_timeout=10
            )

        except Exception as error:

            print("WebSocket connection:", error)

        api_connected = False

        time.sleep(10)


def rest_worker():

    global controllers
    global atis_data

    while True:

        for endpoint in ["controllers", "atis"]:

            try:

                response = requests.get(
                    "https://24data.ptfs.app/"
                    + endpoint,
                    timeout=8
                )

                response.raise_for_status()

                result = response.json()

                if isinstance(result, list):

                    with data_lock:

                        if endpoint == "controllers":
                            controllers = result

                        else:
                            atis_data = result

            except requests.RequestException as error:

                print(endpoint, error)

        time.sleep(12)


@app.route("/api/data")
def api_data():

    require_login()

    with data_lock:

        cutoff = time.time() - 7200

        expired = [
            key
            for key, plan in flightplans.items()
            if plan.get("_received", 0) < cutoff
        ]

        for key in expired:
            del flightplans[key]

        return jsonify({
            "connected": api_connected,
            "flightplans": list(flightplans.values()),
            "controllers": controllers,
            "atis": atis_data,
            "centres": AIRPORT_CENTRE
        })


# ==========================================
# WEBSITE
# ==========================================

HTML = r"""
<!DOCTYPE html>
<html lang="en">

<head>

<meta charset="UTF-8">

<meta name="viewport"
content="width=device-width, initial-scale=1">

<title>ATC24 Clearance Studio</title>

<style>

:root {
    --accent: #ff902b;
    --sidebar-width: 320px;
}

* {
    box-sizing: border-box;
}

body {
    margin: 0;
    background: #080808;
    color: #f4f4f4;
    font-family: Arial, sans-serif;
}

header {
    height: 72px;
    padding: 15px 22px;
    background: #111;
    border-bottom: 1px solid #303030;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 15px;
}

.logo {
    color: var(--accent);
    font-weight: bold;
    font-size: 21px;
}

.subtitle {
    color: #999;
    font-size: 12px;
    margin-top: 5px;
}

h1 {
    font-size: 28px;
    margin-top: 0;
}

h2 {
    font-size: 18px;
    margin-top: 0;
}

h3 {
    color: var(--accent);
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 1px;
}

label {
    display: block;
    font-size: 12px;
    color: #aaa;
    margin-bottom: 6px;
}

input, select, textarea {
    width: 100%;
    min-width: 0;
    padding: 11px;
    background: #090909;
    color: white;
    border: 1px solid #444;
    border-radius: 8px;
    font: inherit;
}

input:focus,
select:focus,
textarea:focus {
    outline: 2px solid var(--accent);
}

textarea {
    min-height: 220px;
    resize: vertical;
    font-family: Consolas, monospace;
    font-size: 12px;
    line-height: 1.7;
}

button, .button {
    background: var(--accent);
    color: #111;
    font-weight: bold;
    padding: 12px 16px;
    border: none;
    border-radius: 8px;
    cursor: pointer;
    text-decoration: none;
    display: inline-block;
}

button:hover {
    filter: brightness(1.12);
}

.secondary {
    background: #292929;
    color: white;
    border: 1px solid #444;
}

.panel {
    background: #171717;
    border: 1px solid #343434;
    border-radius: 14px;
    padding: 22px;
    min-width: 0;
}

.workspace {
    transition: margin-left .35s ease;
}

body.sidebar-open .workspace {
    margin-left: var(--sidebar-width);
}

.dashboard {
    max-width: 1450px;
    margin: 35px auto;
    padding: 0 25px;
    display: grid;
    grid-template-columns: 360px minmax(0, 1fr);
    gap: 22px;
    align-items: start;
}

.muted {
    color: #999;
    font-size: 12px;
}

.status {
    font-size: 12px;
    color: var(--accent);
}

.aircraft {
    width: 100%;
    background: #202020;
    color: white;
    text-align: left;
    border: 1px solid #404040;
    border-radius: 13px;
    padding: 23px 19px;
    margin-top: 13px;
}

.aircraft:hover,
.aircraft.selected {
    background: #302319;
    border-color: var(--accent);
}

.aircraft strong {
    display: block;
    font-size: 20px;
}

.aircraft small {
    display: block;
    color: #bbb;
    font-size: 13px;
    margin-top: 9px;
}

.configuration {
    margin-bottom: 22px;
    background: #191919;
    border: 1px solid #383838;
    border-radius: 11px;
    overflow: hidden;
}

.configuration summary {
    padding: 18px;
    cursor: pointer;
    font-weight: bold;
    color: var(--accent);
}

.config-content {
    padding: 20px;
    border-top: 1px solid #333;
}

.form-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0,1fr));
    gap: 14px;
}

.full {
    grid-column: span 2;
}

.output {
    background: #090909;
    border: 1px solid #55412d;
    border-radius: 10px;
    padding: 21px;
    min-height: 170px;
    line-height: 1.9;
    font-size: 16px;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}

.actions {
    display: flex;
    gap: 9px;
    flex-wrap: wrap;
    margin-top: 14px;
}

.notice {
    background: #241b13;
    color: #c7b19c;
    padding: 13px;
    border: 1px solid #4c3623;
    border-radius: 9px;
    font-size: 12px;
    margin-top: 18px;
}

/* ======================================
   SMALL SIDEBAR BUTTON
====================================== */

#sidebarToggle {
    position: fixed;
    top: 85px;
    left: 10px;
    z-index: 20;
    width: 34px;
    height: 34px;
    padding: 0;
    display: grid;
    place-items: center;
    border-radius: 8px;
    font-size: 17px;
    transition: left .35s ease;
}

body.sidebar-open #sidebarToggle {
    left: calc(var(--sidebar-width) + 10px);
}

/* ======================================
   ANIMATED SIDEBAR
====================================== */

#sidebar {
    position: fixed;
    top: 72px;
    bottom: 0;
    left: 0;
    width: var(--sidebar-width);
    background: #151515;
    border-right: 1px solid #404040;
    padding: 24px;
    overflow-y: auto;
    z-index: 10;

    transform: translateX(-100%);
    transition: transform .35s ease;
}

body.sidebar-open #sidebar {
    transform: translateX(0);
}

.sidebar-tabs {
    display: grid;
    gap: 9px;
}

.sidebar-tab {
    background: #242424;
    color: #ddd;
    text-align: left;
    border: 1px solid #3a3a3a;
    padding: 15px;
}

.sidebar-tab.active {
    color: var(--accent);
    border-color: var(--accent);
}

.sidebar-section {
    display: none;
    margin-top: 25px;
}

.sidebar-section.active {
    display: block;
}

#atisContent {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-family: Consolas, monospace;
    font-size: 12px;
    line-height: 1.8;
}

#accentPicker {
    height: 58px;
    padding: 5px;
}

.login {
    max-width: 460px;
    margin: 12vh auto;
    text-align: center;
}

/* ======================================
   RESPONSIVE DESIGN
====================================== */

@media(max-width: 1000px) {

    .dashboard {
        grid-template-columns: 1fr;
    }
}

@media(max-width: 700px) {

    :root {
        --sidebar-width: min(300px, 83vw);
    }

    body.sidebar-open .workspace {
        margin-left: 0;
    }

    .dashboard {
        padding: 60px 13px 20px;
        margin: 0;
    }

    .panel {
        padding: 17px;
    }

    .logo {
        font-size: 16px;
    }

    .form-grid {
        grid-template-columns: 1fr 1fr;
    }
}

@media(prefers-reduced-motion: reduce) {

    #sidebar,
    #sidebarToggle,
    .workspace {
        transition: none;
    }
}

</style>

</head>

<body>

<header>

<div>
    <div class="logo">
        ATC24 / CLEARANCE STUDIO
    </div>

    <div class="subtitle">
        Live IFR Clearance Management
    </div>
</div>

<div id="account"></div>

</header>

<div id="application"></div>

<script>

const USER = __USER_JSON__;
const CSRF = __CSRF_JSON__;

function el(id) {
    return document.getElementById(id);
}

const DEFAULT_TEMPLATE =
    "{CALLSIGN}, {STATION}, cleared to " +
    "{DESTINATION} via {ROUTING}. " +
    "Runway {RUNWAY}. " +
    "Initial climb {CLIMB} feet. " +
    "Expect {FLIGHT_LEVEL}. " +
    "{DEPARTURE_CONTACT}. " +
    "Squawk {SQUAWK}. " +
    "Information {ATIS}, QNH {QNH}.";

if (!USER) {

    el("application").innerHTML = `
        <section class="panel login">

            <h2>Welcome to Clearance Studio</h2>

            <p>
                Log in with Discord to access the
                IFR clearance generator.
            </p>

            <a class="button" href="/login">
                Login with Discord
            </a>

        </section>
    `;

} else {

    initialiseDashboard();
}

function initialiseDashboard() {

    // ======================================
    // ACCOUNT
    // ======================================

    el("account").textContent =
        USER.name + " · Logged in ";

    const logoutForm = document.createElement("form");

    logoutForm.method = "POST";
    logoutForm.action = "/logout";
    logoutForm.style.display = "inline";

    const csrfInput = document.createElement("input");

    csrfInput.type = "hidden";
    csrfInput.name = "csrf";
    csrfInput.value = CSRF;

    const logoutButton = document.createElement("button");

    logoutButton.textContent = "Logout";
    logoutButton.className = "secondary";

    logoutForm.append(csrfInput, logoutButton);

    el("account").appendChild(logoutForm);

    // ======================================
    // DASHBOARD
    // ======================================

    el("application").innerHTML = `

    <button id="sidebarToggle"
    aria-expanded="false"
    aria-label="Toggle sidebar">
        ☰
    </button>

    <aside id="sidebar">

        <h2>Controller Tools</h2>

        <div class="sidebar-tabs">

            <button class="sidebar-tab active"
            data-section="atisSection">
                Airport ATIS
            </button>

            <button class="sidebar-tab"
            data-section="templateSection">
                Clearance Template
            </button>

            <button class="sidebar-tab"
            data-section="appearanceSection">
                Appearance
            </button>

        </div>

        <section id="atisSection"
        class="sidebar-section active">

            <h3>Airport ATIS</h3>

            <div id="atisContent">
                Select an ATC station.
            </div>

        </section>

        <section id="templateSection"
        class="sidebar-section">

            <h3>Your Custom Clearance</h3>

            <label>Clearance Template</label>

            <textarea id="template"></textarea>

            <p class="muted">
                Available placeholders:
                {CALLSIGN}, {DESTINATION},
                {ROUTING}, {FLIGHT_LEVEL},
                {SQUAWK}, {CLIMB},
                {RUNWAY}, {ATIS}, {QNH},
                {CENTRE}, {FREQUENCY},
                {DEPARTURE_CONTACT}.
            </p>

            <div class="actions">

                <button id="saveTemplate">
                    Save Template
                </button>

                <button id="resetTemplate"
                class="secondary">
                    Reset
                </button>

            </div>

        </section>

        <section id="appearanceSection"
        class="sidebar-section">

            <h3>Appearance</h3>

            <label>Accent Colour</label>

            <input type="color"
            id="accentPicker"
            value="#ff902b">

            <div class="actions">

                <button id="saveAppearance">
                    Save Colour
                </button>

                <button id="resetAppearance"
                class="secondary">
                    Reset Colour
                </button>

            </div>

        </section>

    </aside>

    <main class="workspace">

        <div class="dashboard">

            <section class="panel">

                <h2>ATC Station</h2>

                <label>Select Station</label>

                <select id="stationSelector">
                    <option value="">
                        Choose a station
                    </option>
                </select>

                <p id="apiStatus" class="status">
                    Connecting...
                </p>

                <h3>Filed IFR Flight Plans</h3>

                <div id="aircraftList"></div>

                <div class="notice">
                    Aircraft appear after filing
                    an IFR flight plan.
                </div>

            </section>

            <section class="panel">

                <details class="configuration"
                id="configuration">

                    <summary>
                        Clearance Configuration
                    </summary>

                    <div class="config-content">

                        <div class="form-grid">

                            <div>
                                <label>Callsign</label>
                                <input id="callsign">
                            </div>

                            <div>
                                <label>Aircraft Type</label>
                                <input id="aircraftType">
                            </div>

                            <div>
                                <label>Departure</label>
                                <input id="departure">
                            </div>

                            <div>
                                <label>Destination</label>
                                <input id="destination">
                            </div>

                            <div class="full">
                                <label>Filed Route</label>
                                <input id="route">
                            </div>

                            <div>
                                <label>Flight Level</label>
                                <input id="flightLevel">
                            </div>

                            <div>
                                <label>ATC Station</label>
                                <input id="station">
                            </div>

                            <div>
                                <label>Runway</label>
                                <input id="runway">
                            </div>

                            <div>
                                <label>Initial Climb</label>
                                <input id="climb" value="3000">
                            </div>

                            <div>
                                <label>Routing Type</label>

                                <select id="routingType">

                                    <option value="asfiled">
                                        As Filed
                                    </option>

                                    <option value="vectors">
                                        Radar Vectors
                                    </option>

                                    <option value="sid">
                                        SID
                                    </option>

                                    <option value="direct">
                                        GPS Direct
                                    </option>

                                </select>

                            </div>

                            <div>
                                <label>Routing Detail</label>
                                <input id="routingDetail">
                            </div>

                            <div>
                                <label>Departure Centre</label>
                                <input id="centre" readonly>
                            </div>

                            <div>
                                <label>Centre Frequency</label>
                                <input id="frequency"
                                placeholder="Enter verified frequency">
                            </div>

                            <div>
                                <label>Squawk Code</label>
                                <input id="squawk" readonly>
                            </div>

                            <div>
                                <label>ATIS</label>
                                <input id="atis">
                            </div>

                            <div>
                                <label>QNH</label>
                                <input id="qnh">
                            </div>

                        </div>

                    </div>

                </details>

                <h2>Generated IFR Clearance</h2>

                <div class="output" id="output">
                    Select an aircraft.
                </div>

                <div class="actions">

                    <button id="copyClearance">
                        Copy Clearance
                    </button>

                    <button id="regenerateSquawk"
                    class="secondary">
                        Regenerate Squawk
                    </button>

                </div>

                <p id="message" class="status"></p>

                <div class="notice">
                    Verify the squawk code and departure
                    frequency before issuing a clearance.
                </div>

            </section>

        </div>

    </main>
    `;

    setupFunctions();
}

function setupFunctions() {

    let flightplans = [];
    let controllers = [];
    let atisData = [];
    let centres = {};

    let selectedStation = "";
    let selectedAircraft = "";

    const fields = [
        "callsign",
        "aircraftType",
        "departure",
        "destination",
        "route",
        "flightLevel",
        "station",
        "runway",
        "climb",
        "routingType",
        "routingDetail",
        "centre",
        "frequency",
        "squawk",
        "atis",
        "qnh"
    ];

    // ======================================
    // SIDEBAR
    // ======================================

    el("sidebarToggle").addEventListener(
        "click",
        function() {

            const open =
                document.body.classList.toggle(
                    "sidebar-open"
                );

            this.textContent = open ? "×" : "☰";

            this.setAttribute(
                "aria-expanded",
                String(open)
            );
        }
    );

    document.querySelectorAll(
        ".sidebar-tab"
    ).forEach(button => {

        button.addEventListener(
            "click",
            function() {

                document.querySelectorAll(
                    ".sidebar-tab"
                ).forEach(item => {

                    item.classList.remove("active");
                });

                document.querySelectorAll(
                    ".sidebar-section"
                ).forEach(section => {

                    section.classList.remove("active");
                });

                this.classList.add("active");

                el(this.dataset.section).classList.add(
                    "active"
                );
            }
        );
    });

    // ======================================
    // ACCENT COLOUR
    // ======================================

    function changeAccent(colour) {

        document.documentElement.style.setProperty(
            "--accent",
            colour
        );

        el("accentPicker").value = colour;
    }

    el("accentPicker").addEventListener(
        "input",
        function() {

            changeAccent(this.value);
        }
    );

    el("resetAppearance").addEventListener(
        "click",
        function() {

            changeAccent("#ff902b");
        }
    );

    // ======================================
    // ROUTING
    // ======================================

    function getRouting() {

        const type = el("routingType").value;

        const detail =
            el("routingDetail").value.trim();

        if (type === "sid") {

            return detail
                ? detail + " departure, then as filed"
                : "SID not specified";
        }

        if (type === "vectors") {

            return "radar vectors" +
                (detail ? " " + detail : "");
        }

        if (type === "direct") {

            return "direct " +
                (detail || el("destination").value);
        }

        return "as filed";
    }

    // ======================================
    // CLEARANCE GENERATOR
    // ======================================

    function generateClearance() {

        const values = {

            CALLSIGN: el("callsign").value,

            AIRCRAFT_TYPE: el("aircraftType").value,

            DEPARTURE: el("departure").value,

            DESTINATION: el("destination").value,

            ROUTE: el("route").value,

            FLIGHT_LEVEL: el("flightLevel").value,

            STATION: el("station").value,

            RUNWAY: el("runway").value,

            CLIMB: el("climb").value,

            ROUTING: getRouting(),

            CENTRE: el("centre").value,

            FREQUENCY: el("frequency").value,

            SQUAWK: el("squawk").value,

            ATIS: el("atis").value,

            QNH: el("qnh").value

        };

        const centre = values.CENTRE;
        const frequency = values.FREQUENCY;

        if (centre) {

            values.DEPARTURE_CONTACT =
                "Contact " + centre +
                (frequency ? " on " + frequency : "");

        } else {

            values.DEPARTURE_CONTACT =
                "Departure Centre to be confirmed";
        }

        const text = el("template").value.replace(

            /\{([A-Z_]+)\}/g,

            function(match, key) {

                return Object.prototype.hasOwnProperty.call(
                    values,
                    key
                ) ? values[key] : match;

            }
        );

        el("output").textContent = text;
    }

    // ======================================
    // ATIS
    // ======================================

    function getAtis(airport) {

        const entry = atisData.find(
            a => a.airport === airport
        );

        if (!entry) {

            return {
                letter: "",
                runway: "",
                qnh: "",
                content: ""
            };
        }

        const content = entry.content ||
            (entry.lines || []).join("\n");

        const runway = content.match(
            /DEP\s+RWY\s+(\d{1,2}[LRC]?)/i
        );

        const qnh = content.match(
            /\bQ(\d{4})\b/i
        );

        return {

            letter: entry.letter || "",

            runway: runway ? runway[1] : "",

            qnh: qnh ? qnh[1] : "",

            content: content
        };
    }

    function updateAtis() {

        const airport =
            selectedStation.split("_")[0];

        const atis = getAtis(airport);

        el("atisContent").textContent =
            atis.content ||
            "No ATIS available for this airport.";
    }

    // ======================================
    // AUTOMATIC SQUAWK
    // ======================================

    async function assignSquawk(regenerate = false) {

        if (!selectedAircraft) {
            return;
        }

        try {

            const response = await fetch(
                "/api/squawk",
                {
                    method: "POST",

                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRF-Token": CSRF
                    },

                    body: JSON.stringify({
                        flight: selectedAircraft,
                        regenerate: regenerate
                    })
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(
                    data.error || "Squawk allocation failed"
                );
            }

            el("squawk").value = data.code;

            el("message").textContent =
                data.message || "Squawk assigned.";

            generateClearance();

        } catch (error) {

            el("message").textContent =
                String(error);
        }
    }

    // ======================================
    // SELECT AIRCRAFT
    // ======================================

    function selectAircraft(id) {

        const plan = flightplans.find(
            p => p._id === id
        );

        if (!plan) {
            return;
        }

        selectedAircraft = id;

        const atis = getAtis(plan.departing);

        const route = String(
            plan.route || ""
        ).trim();

        const missingRoute =
            !route ||
            ["N/A", "NA", "NONE", "-"].includes(
                route.toUpperCase()
            );

        const values = {

            callsign: plan.callsign || "",

            aircraftType: plan.aircraft || "",

            departure: plan.departing || "",

            destination: plan.arriving || "",

            route: missingRoute ? "" : route,

            flightLevel: plan.flightlevel || "",

            station: selectedStation,

            runway: atis.runway,

            climb: "3000",

            routingType: missingRoute
                ? "vectors"
                : "asfiled",

            routingDetail: "",

            centre: centres[plan.departing] || "",

            frequency: "",

            squawk: "",

            atis: atis.letter,

            qnh: atis.qnh

        };

        fields.forEach(field => {

            el(field).value = values[field];

        });

        renderAircraft();

        generateClearance();

        assignSquawk();
    }

    // ======================================
    // AIRCRAFT LIST
    // ======================================

    function renderAircraft() {

        const airport =
            selectedStation.split("_")[0];

        const list = el("aircraftList");

        list.replaceChildren();

        const filtered = flightplans.filter(plan => {

            return airport &&
                plan.departing === airport &&
                String(
                    plan.flightrules || ""
                ).toUpperCase() === "IFR";

        });

        if (!filtered.length) {

            list.textContent =
                "No IFR flight plans received yet.";

            return;
        }

        filtered.forEach(plan => {

            const card = document.createElement("button");

            card.type = "button";
            card.className = "aircraft";

            if (selectedAircraft === plan._id) {
                card.classList.add("selected");
            }

            const callsign =
                document.createElement("strong");

            callsign.textContent =
                plan.callsign || "Unknown";

            const details =
                document.createElement("small");

            details.textContent =
                (plan.aircraft || "") +
                " | " +
                (plan.departing || "") +
                " → " +
                (plan.arriving || "") +
                " | " +
                (plan.flightlevel || "");

            card.append(callsign, details);

            card.addEventListener(
                "click",
                function() {

                    selectAircraft(plan._id);
                }
            );

            list.appendChild(card);
        });
    }

    // ======================================
    // LIVE DATA
    // ======================================

    async function updateData() {

        try {

            const response = await fetch(
                "/api/data",
                {cache: "no-store"}
            );

            if (!response.ok) {
                throw new Error("API error");
            }

            const data = await response.json();

            flightplans = data.flightplans || [];

            controllers = data.controllers || [];

            atisData = data.atis || [];

            centres = data.centres || {};

            el("apiStatus").textContent =
                data.connected
                    ? "● ATC24 Connected"
                    : "○ Reconnecting...";

            const selector =
                el("stationSelector");

            const previous = selector.value;

            const stations = controllers

                .filter(c =>
                    c.holder &&
                    !c.claimable &&
                    c.airport &&
                    c.position
                )

                .map(c =>
                    c.airport + "_" + c.position
                );

            const unique = [
                ...new Set(stations)
            ].sort();

            selector.replaceChildren();

            selector.add(
                new Option("Choose a station", "")
            );

            unique.forEach(station => {

                selector.add(
                    new Option(station, station)
                );
            });

            if (unique.includes(previous)) {

                selector.value = previous;

                selectedStation = previous;

            } else {

                selectedStation = "";
                selectedAircraft = "";

            }

            renderAircraft();

            updateAtis();

        } catch (error) {

            el("apiStatus").textContent =
                "API connection error";

        }
    }

    // ======================================
    // PREFERENCES
    // ======================================

    async function savePreferences() {

        try {

            const response = await fetch(
                "/api/preferences",
                {
                    method: "POST",

                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRF-Token": CSRF
                    },

                    body: JSON.stringify({

                        template: el("template").value,

                        colour: el("accentPicker").value

                    })
                }
            );

            if (!response.ok) {
                throw new Error("Save failed");
            }

            el("message").textContent =
                "Preferences saved successfully!";

        } catch (error) {

            el("message").textContent =
                "Unable to save preferences.";
        }
    }

    async function loadPreferences() {

        try {

            const response = await fetch(
                "/api/preferences"
            );

            const data = await response.json();

            if (data.template !== null &&
                data.template !== undefined) {

                el("template").value = data.template;
            }

            if (data.colour) {

                changeAccent(data.colour);
            }

            generateClearance();

        } catch (error) {

            console.log("Preferences unavailable");
        }
    }

    // ======================================
    // EVENTS
    // ======================================

    el("stationSelector").addEventListener(
        "change",
        function() {

            selectedStation = this.value;

            selectedAircraft = "";

            const airport =
                selectedStation.split("_")[0];

            el("station").value =
                selectedStation;

            el("centre").value =
                centres[airport] || "";

            el("frequency").value = "";

            renderAircraft();

            updateAtis();

            generateClearance();
        }
    );

    el("regenerateSquawk").addEventListener(
        "click",
        function() {

            assignSquawk(true);
        }
    );

    el("saveTemplate").addEventListener(
        "click",
        savePreferences
    );

    el("saveAppearance").addEventListener(
        "click",
        savePreferences
    );

    el("resetTemplate").addEventListener(
        "click",
        function() {

            el("template").value =
                DEFAULT_TEMPLATE;

            generateClearance();
        }
    );

    el("copyClearance").addEventListener(
        "click",
        async function() {

            try {

                await navigator.clipboard.writeText(
                    el("output").textContent
                );

                el("message").textContent =
                    "Clearance copied!";

            } catch (error) {

                el("message").textContent =
                    "Unable to copy clearance.";
            }
        }
    );

    fields.forEach(field => {

        el(field).addEventListener(
            "input",
            generateClearance
        );
    });

    el("template").addEventListener(
        "input",
        generateClearance
    );

    // ======================================
    // INITIALISE
    // ======================================

    el("template").value =
        DEFAULT_TEMPLATE;

    generateClearance();

    loadPreferences();

    updateData();

    setInterval(updateData, 4000);
}

</script>

</body>
</html>
"""

# ==========================================
# HOME
# ==========================================

@app.route("/")
def home():

    user_data = json.dumps(
        current_user()
    ).replace("<", "\\u003c")

    csrf_data = json.dumps(
        session.get("csrf", "")
    ).replace("<", "\\u003c")

    return (
        HTML
        .replace("__USER_JSON__", user_data)
        .replace("__CSRF_JSON__", csrf_data)
    )


# ==========================================
# START CONNECTIONS
# ==========================================

threading.Thread(
    target=websocket_worker,
    daemon=True
).start()

threading.Thread(
    target=rest_worker,
    daemon=True
).start()


if __name__ == "__main__":

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        use_reloader=False
    )
