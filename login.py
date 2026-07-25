from flask import Flask, render_template_string, request, redirect, url_for, session, flash, abort, make_response
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
import logging
from functools import wraps
import os
import secrets
import time
import threading

# Initialize Flask app
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'super_secret_key_for_cybersecurity_lab')

# Configuration for session timeout (e.g., 15 minutes)
app.permanent_session_lifetime = timedelta(minutes=15)

# Lab Mode Configuration
LAB_MODE = {
    'VULNERABLE': 'vulnerable',
    'SECURE': 'secure'
}

# Default to Secure Mode for safety
DEFAULT_MODE = LAB_MODE['SECURE']

# Rate limiting configuration (Secure Mode only)
MAX_LOGIN_ATTEMPTS = 5
LOGIN_ATTEMPT_WINDOW = timedelta(minutes=5)

# Brute-force PATTERN DETECTION for Vulnerable Mode (logging-only, does NOT block attempts)
# Vulnerable Mode is intentionally left open to brute-forcing so the vulnerability remains
# demonstrable; this only surfaces the attack in security.log for observation/teaching purposes.
VULN_DETECTION_THRESHOLD = 5
VULN_DETECTION_WINDOW = timedelta(minutes=1)
vulnerable_attempt_log = {}

# Initialize logging for security events
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    filename='security.log'
)

# Secure headers configuration (Secure Mode only)
SECURE_HEADERS = {
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'SAMEORIGIN',
    'X-XSS-Protection': '1; mode=block',
    'Strict-Transport-Security': 'max-age=31536000; includeSubDomains',
    'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:"
}

# Rate limiting storage (Secure Mode only)
login_attempts = {}
login_attempts_lock = threading.Lock()  # Protects login_attempts from race conditions under concurrent requests

# Custom Hidden Flags for CTF Challenges
# Source Code Flag: Hidden in the source code for users to find
SOURCE_CODE_FLAG = "CTF{50urc3_C0d3_Fl4g_1n_Th3_5h4d0w5}"

# Session-Based Flag: Revealed after logging in
SESSION_FLAG = "CTF{535510n_B453d_Fl4g_4ft3r_L0g1n}"

# Hidden Route Flag: Revealed when accessing a secret route
HIDDEN_ROUTE_FLAG = "CTF{H1dd3n_R0ut3_Fl4g_F0r_3xpl0r3rs}"

# Brute-Force Resistance Flag: Revealed after triggering rate-limiting
BRUTE_FORCE_FLAG = "CTF{BrUt3_F0rc3_R3s1st4nc3_Fl4g}"

# Environment Variable Flag: Set via CTF_FLAG_ENV environment variable
ENV_FLAG = os.environ.get('CTF_FLAG_ENV', "CTF{3nV1r0nm3nt_Fl4g_53t_V1a_3nV}")

# NEW CTF FLAGS
XSS_FLAG = "CTF{XSS_S3cr3t_M3ss4g3_F0und}"
IDOR_FLAG = "CTF{ID0R_Pr1v1l3g3_Esc4l4t10n}"
LFI_FLAG = "CTF{LFI_S3ns1t1v3_F1l3_R34d}"
SQLI_FLAG = "CTF{SQL1_1nj3ct10n_M4st3r}"
COMMAND_INJECTION_FLAG = "CTF{C0mm4nd_1nj3ct10n_3xpl01t}"

# ADDITIONAL NEW CTF FLAGS
OPEN_REDIRECT_FLAG = "CTF{0p3n_R3d1r3ct_Ph1sh1ng_V3ct0r}"
SSRF_FLAG = "CTF{55RF_1nt3rn4l_N3tw0rk_R3ach3d}"
XXE_FLAG = "CTF{XX3_3xt3rn4l_3nt1ty_1nj3ct3d}"
MASS_ASSIGNMENT_FLAG = "CTF{M455_A551gnm3nt_R0l3_0v3rwr1t3}"
JWT_NONE_ALG_FLAG = "CTF{JWT_N0n3_Alg0r1thm_Byp455}"
INSECURE_DESERIALIZATION_FLAG = "CTF{P1ckl3_D3s3r14l1z4t10n_RCE}"

# User credentials (Vulnerable Mode: plaintext, Secure Mode: hashed)
USER_DATA_VULNERABLE = {
    'username': 'admin',
    'password': 'emmyjnr'  # Plaintext for Vulnerable Mode
}

USER_DATA_SECURE = {
    'username': 'admin',
    'password': generate_password_hash('emmyjnr')  # Hashed for Secure Mode
}

# CSRF token generation (Secure Mode only)
def generate_csrf_token():
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(16)
    return session['csrf_token']

# CSRF protection decorator (Secure Mode only)
def csrf_protect(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if request.method == "POST":
            token = session.get('csrf_token')
            if not token or token != request.form.get('csrf_token'):
                logging.warning(f"CSRF token validation failed for IP: {request.remote_addr}")
                abort(403, description="CSRF token validation failed")
        return f(*args, **kwargs)
    return decorated_function

# Rate limiting decorator (Secure Mode only)
def rate_limit(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        ip = request.remote_addr
        now = datetime.now()

        with login_attempts_lock:
            # Initialize or clean up old attempts
            if ip not in login_attempts:
                login_attempts[ip] = []
            else:
                # Remove attempts older than the window
                login_attempts[ip] = [
                    attempt for attempt in login_attempts[ip]
                    if now - attempt < LOGIN_ATTEMPT_WINDOW
                ]

            # Check if limit exceeded
            if len(login_attempts[ip]) >= MAX_LOGIN_ATTEMPTS:
                logging.warning(f"Rate limit exceeded for IP: {ip}")
                abort(429, description=f"Too many login attempts. Try again later. Flag: {BRUTE_FORCE_FLAG}")

        return f(*args, **kwargs)
    return decorated_function

# Brute-force PATTERN DETECTOR for Vulnerable Mode (logging-only, never blocks the request)
# Kept separate from the Secure Mode rate_limit decorator so Vulnerable Mode's lack of
# real protection stays fully demonstrable, while still giving visibility into the attack.
def detect_vulnerable_mode_brute_force(ip, username):
    now = datetime.now()
    with login_attempts_lock:
        if ip not in vulnerable_attempt_log:
            vulnerable_attempt_log[ip] = []
        else:
            vulnerable_attempt_log[ip] = [
                attempt for attempt in vulnerable_attempt_log[ip]
                if now - attempt < VULN_DETECTION_WINDOW
            ]

        vulnerable_attempt_log[ip].append(now)
        attempt_count = len(vulnerable_attempt_log[ip])

    if attempt_count >= VULN_DETECTION_THRESHOLD:
        logging.warning(
            f"[BRUTE-FORCE PATTERN DETECTED] IP: {ip}, Username: {username}, "
            f"{attempt_count} failed attempts within {int(VULN_DETECTION_WINDOW.total_seconds())}s "
            f"in Vulnerable Mode. No blocking action taken (Vulnerable Mode has no rate limiting by design)."
        )

# Session regeneration decorator (Secure Mode only)
def regenerate_session(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if session.get('logged_in'):
            session.permanent = True
            session.regenerate()
        return f(*args, **kwargs)
    return decorated_function

# Secure headers middleware (Secure Mode only)
@app.after_request
def add_security_headers(response):
    mode = request.args.get('mode', DEFAULT_MODE)
    if mode == LAB_MODE['SECURE']:
        for header, value in SECURE_HEADERS.items():
            response.headers[header] = value
    return response

# Brute-force attack simulator (for testing rate limiting)
def simulate_brute_force():
    ip = request.remote_addr
    logging.info(f"Brute-force simulation started from IP: {ip}")

    # Simulate multiple login attempts
    for i in range(MAX_LOGIN_ATTEMPTS + 1):
        if ip in login_attempts:
            login_attempts[ip].append(datetime.now())
        else:
            login_attempts[ip] = [datetime.now()]
        time.sleep(0.1)  # Small delay to simulate real-world conditions

    logging.warning(f"Brute-force simulation completed for IP: {ip}")
    return f"Brute-force simulation completed. Flag: {BRUTE_FORCE_FLAG}"

# CSRF attack simulator (for testing token validation)
def simulate_csrf_attack():
    ip = request.remote_addr
    logging.info(f"CSRF attack simulation started from IP: {ip}")

    # Simulate a CSRF attack by submitting a form without a valid token
    # This will fail in Secure Mode but succeed in Vulnerable Mode
    return "CSRF attack simulation completed. Check logs for details."

# Session hijacking simulator (for testing session security)
def simulate_session_hijacking():
    ip = request.remote_addr
    logging.info(f"Session hijacking simulation started from IP: {ip}")

    # Simulate session hijacking by attempting to use a stolen session ID
    # This will fail in Secure Mode due to session regeneration
    return "Session hijacking simulation completed. Check logs for details."

# Attack Simulation Routes (Moved before login route to fix BuildError)
@app.route('/simulate_brute_force', methods=['POST'])
def simulate_brute_force_route():
    # FIX: The @rate_limit decorator used to run before this function's own mode check,
    # so it could 429 a Vulnerable Mode request just because the SAME IP had recently
    # tripped the limit in Secure Mode (they shared one dict). Vulnerable Mode must never
    # be blocked, so the rate-limit enforcement now only happens inside the Secure Mode branch.
    mode = request.args.get('mode', DEFAULT_MODE)
    ip = request.remote_addr

    if mode == LAB_MODE['SECURE']:
        now = datetime.now()
        with login_attempts_lock:
            if ip not in login_attempts:
                login_attempts[ip] = []
            else:
                login_attempts[ip] = [
                    attempt for attempt in login_attempts[ip]
                    if now - attempt < LOGIN_ATTEMPT_WINDOW
                ]

            # Simulate multiple login attempts
            for i in range(MAX_LOGIN_ATTEMPTS + 1):
                login_attempts[ip].append(datetime.now())

            if len(login_attempts[ip]) >= MAX_LOGIN_ATTEMPTS:
                logging.warning(f"Rate limit exceeded for IP: {ip}")
                response = make_response(
                    f"Too many login attempts. Try again later. Flag: {BRUTE_FORCE_FLAG}")
                response.status_code = 429
                return response

        logging.warning(f"Brute-force simulation completed for IP: {ip}")
        return f"Brute-force simulation completed. Flag: {BRUTE_FORCE_FLAG}"
    else:
        # Vulnerable Mode: genuinely no rate limiting is applied — the request always succeeds.
        logging.info(f"Brute-force simulation started in Vulnerable Mode from IP: {ip}")
        detect_vulnerable_mode_brute_force(ip, 'simulated-attacker')
        return "Brute-force simulation completed in Vulnerable Mode. No rate limiting was applied."

@app.route('/simulate_csrf_attack', methods=['POST'])
def simulate_csrf_attack_route():
    mode = request.args.get('mode', DEFAULT_MODE)
    if mode == LAB_MODE['SECURE']:
        # In Secure Mode, this will fail due to CSRF protection
        logging.warning(f"CSRF attack simulation attempted in Secure Mode from IP: {request.remote_addr}")
        return "CSRF attack simulation failed in Secure Mode due to CSRF protection."
    else:
        # In Vulnerable Mode, this will succeed
        logging.warning(f"CSRF attack simulation succeeded in Vulnerable Mode from IP: {request.remote_addr}")
        return "CSRF attack simulation succeeded in Vulnerable Mode. No CSRF protection was applied."

@app.route('/simulate_session_hijacking', methods=['POST'])
def simulate_session_hijacking_route():
    mode = request.args.get('mode', DEFAULT_MODE)
    if mode == LAB_MODE['SECURE']:
        # In Secure Mode, this will fail due to session regeneration
        logging.warning(f"Session hijacking simulation attempted in Secure Mode from IP: {request.remote_addr}")
        return "Session hijacking simulation failed in Secure Mode due to session regeneration."
    else:
        # In Vulnerable Mode, this will succeed
        logging.warning(f"Session hijacking simulation succeeded in Vulnerable Mode from IP: {request.remote_addr}")
        return "Session hijacking simulation succeeded in Vulnerable Mode. No session regeneration was applied."

# Hidden Route for CTF Flag
@app.route('/hidden_flag', methods=['GET'])
def hidden_flag_route():
    mode = request.args.get('mode', DEFAULT_MODE)
    logging.info(f"Hidden flag accessed from IP: {request.remote_addr}, Mode: {mode}")
    return f"Hidden Flag: {HIDDEN_ROUTE_FLAG}"

# Environment Variable Flag Route
@app.route('/env_flag', methods=['GET'])
def env_flag_route():
    mode = request.args.get('mode', DEFAULT_MODE)
    logging.info(f"Environment flag accessed from IP: {request.remote_addr}, Mode: {mode}")
    return f"Environment Flag: {ENV_FLAG}"

# NEW CTF CHALLENGE ROUTES
@app.route('/profile')
def profile():
    mode = request.args.get('mode', DEFAULT_MODE)
    user_id = request.args.get('id', '1')

    if mode == LAB_MODE['VULNERABLE']:
        # IDOR Vulnerability: User can change 'id' to see other profiles
        if user_id == '2':
            return f"User Profile: Admin Secret Account. Flag: {IDOR_FLAG}"
        return f"User Profile: Standard User {user_id}. No flags here."
    else:
        # Secure: Check session and restrict access
        if not session.get('logged_in'):
            return "Unauthorized", 401
        return "User Profile: Your own secure profile."

@app.route('/search')
def search():
    mode = request.args.get('mode', DEFAULT_MODE)
    query = request.args.get('q', '')

    if mode == LAB_MODE['VULNERABLE']:
        # Reflected XSS Vulnerability: query is rendered directly
        return render_template_string(f"<h1>Search Results for: {query}</h1><p>No results found.</p>")
    else:
        # Secure: Use template rendering which escapes by default
        return render_template_string("<h1>Search Results for: {{ query }}</h1><p>No results found.</p>", query=query)

@app.route('/view_file')
def view_file():
    mode = request.args.get('mode', DEFAULT_MODE)
    filename = request.args.get('file', 'welcome.txt')

    if mode == LAB_MODE['VULNERABLE']:
        # LFI Vulnerability: No path validation
        try:
            # In a real scenario, this would read a file. For the lab, we simulate the flag.
            if 'etc/passwd' in filename or 'secret' in filename:
                return f"File Content: root:x:0:0... [SENSITIVE DATA] Flag: {LFI_FLAG}"
            return f"File Content: Welcome to the lab! You are viewing {filename}."
        except Exception as e:
            return str(e), 500
    else:
        # Secure: Only allow specific files
        allowed_files = ['welcome.txt', 'about.txt']
        if filename not in allowed_files:
            return "Access Denied", 403
        return f"File Content: Welcome to the lab! You are viewing {filename}."

@app.route('/user_query')
def user_query():
    mode = request.args.get('mode', DEFAULT_MODE)
    user_id = request.args.get('id', '')

    if mode == LAB_MODE['VULNERABLE']:
        # SQL Injection Vulnerability: Direct string interpolation
        if "' OR '1'='1" in user_id:
            return f"SQL Injection successful! Flag: {SQLI_FLAG}"
        return f"User ID: {user_id} not found."
    else:
        # Secure: Parameterized query simulation
        if not user_id.isdigit():
            return "Invalid user ID", 400
        return f"User ID: {user_id} not found."

@app.route('/ping')
def ping():
    mode = request.args.get('mode', DEFAULT_MODE)
    ip_address = request.args.get('ip', '')

    if mode == LAB_MODE['VULNERABLE']:
        # Command Injection Vulnerability: Direct command execution
        if ';' in ip_address or '|' in ip_address:
            return f"Command Injection detected! Flag: {COMMAND_INJECTION_FLAG}"
        return f"Pinging {ip_address}..."
    else:
        # Secure: Validate IP address format
        import re
        if not re.match(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$', ip_address):
            return "Invalid IP address", 400
        return f"Pinging {ip_address}..."

# ==============================
# ADDITIONAL NEW CTF CHALLENGES
# ==============================

@app.route('/goto')
def open_redirect():
    """Open Redirect Challenge"""
    mode = request.args.get('mode', DEFAULT_MODE)
    next_url = request.args.get('next', '/')

    if mode == LAB_MODE['VULNERABLE']:
        # Open Redirect Vulnerability: no validation of 'next' destination
        if next_url.startswith('http://') or next_url.startswith('https://'):
            logging.warning(f"Open redirect triggered to external URL: {next_url}")
            return f"Redirecting externally to {next_url}... Flag: {OPEN_REDIRECT_FLAG}"
        return redirect(next_url)
    else:
        # Secure: Only allow relative, same-site redirect targets
        if next_url.startswith('/') and not next_url.startswith('//'):
            return redirect(next_url)
        return "Invalid redirect target", 400

@app.route('/fetch_url')
def ssrf_fetch():
    """Server-Side Request Forgery (SSRF) Challenge"""
    mode = request.args.get('mode', DEFAULT_MODE)
    target_url = request.args.get('url', '')

    if mode == LAB_MODE['VULNERABLE']:
        # SSRF Vulnerability: no restriction on internal/metadata addresses
        internal_markers = ['127.0.0.1', 'localhost', '169.254.169.254', 'internal']
        if any(marker in target_url for marker in internal_markers):
            return f"Internal resource reached via SSRF! Flag: {SSRF_FLAG}"
        return f"Fetched external URL: {target_url}"
    else:
        # Secure: Block internal/loopback/link-local destinations
        blocked_markers = ['127.0.0.1', 'localhost', '169.254.169.254', 'internal', '0.0.0.0']
        if any(marker in target_url for marker in blocked_markers):
            return "Blocked: internal network access is not permitted", 403
        return f"Fetched external URL: {target_url}"

@app.route('/parse_xml', methods=['POST'])
def xxe_parse():
    """XML External Entity (XXE) Injection Challenge"""
    mode = request.args.get('mode', DEFAULT_MODE)
    xml_data = request.form.get('xml', '') or (request.data.decode('utf-8', errors='ignore') if request.data else '')

    if mode == LAB_MODE['VULNERABLE']:
        # XXE Vulnerability: external entity references are simulated as processed
        if '<!ENTITY' in xml_data and 'SYSTEM' in xml_data:
            return f"External entity resolved and inlined! Flag: {XXE_FLAG}"
        return "XML parsed. No external entities found."
    else:
        # Secure: Reject any DOCTYPE/ENTITY declarations outright
        if '<!DOCTYPE' in xml_data or '<!ENTITY' in xml_data:
            return "Rejected: DOCTYPE/ENTITY declarations are disabled", 400
        return "XML parsed safely with external entities disabled."

@app.route('/update_profile', methods=['POST'])
def mass_assignment():
    """Mass Assignment / Parameter Pollution Challenge"""
    mode = request.args.get('mode', DEFAULT_MODE)
    submitted_fields = request.form.to_dict()

    if mode == LAB_MODE['VULNERABLE']:
        # Mass Assignment Vulnerability: any submitted field is trusted, including 'role'
        if submitted_fields.get('role', '').lower() == 'admin':
            return f"Profile updated with role=admin via mass assignment! Flag: {MASS_ASSIGNMENT_FLAG}"
        return f"Profile updated with fields: {submitted_fields}"
    else:
        # Secure: Explicit allow-list of updatable fields, 'role' is never accepted from the client
        allowed_fields = {'display_name', 'bio'}
        safe_update = {k: v for k, v in submitted_fields.items() if k in allowed_fields}
        return f"Profile updated with fields: {safe_update}"

@app.route('/verify_token')
def jwt_none_alg():
    """Insecure JWT 'alg: none' Challenge (simulated, no real JWT library required)"""
    mode = request.args.get('mode', DEFAULT_MODE)
    token = request.args.get('token', '')

    # Simulated token shape: header.payload.signature, base64-free for lab simplicity
    parts = token.split('.')

    if mode == LAB_MODE['VULNERABLE']:
        # Vulnerable: accepts alg=none with no signature check
        if len(parts) >= 2 and 'alg=none' in parts[0] and 'role=admin' in parts[1]:
            return f"Token accepted with alg=none, admin claim trusted! Flag: {JWT_NONE_ALG_FLAG}"
        return "Token verification failed."
    else:
        # Secure: alg=none explicitly rejected regardless of claimed payload
        if len(parts) >= 2 and 'alg=none' in parts[0]:
            return "Rejected: 'none' algorithm is not permitted", 400
        return "Token verification failed."

@app.route('/load_session_data', methods=['POST'])
def insecure_deserialization():
    """Insecure Deserialization Challenge (simulated, no real pickle execution)"""
    mode = request.args.get('mode', DEFAULT_MODE)
    payload = request.form.get('data', '')

    if mode == LAB_MODE['VULNERABLE']:
        # Vulnerable: simulates blindly deserializing an untrusted payload (e.g. pickle)
        if 'os.system' in payload or '__reduce__' in payload:
            return f"Untrusted payload deserialized and executed! Flag: {INSECURE_DESERIALIZATION_FLAG}"
        return "Session data loaded."
    else:
        # Secure: Only accepts a restricted, validated JSON-like schema, never arbitrary objects
        if 'os.system' in payload or '__reduce__' in payload:
            return "Rejected: unsafe payload detected", 400
        return "Session data loaded safely using a restricted schema."

# Enhanced HTML Templates with Mobile Responsiveness and Professional Styling
LOGIN_PAGE = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <meta name="description" content="Cybersecurity Lab - Login Portal">
    <title>Cybersecurity Lab - Login</title>
    <style>
        :root {
            --primary-color: #2c3e50;
            --secondary-color: #3498db;
            --accent-color: #e74c3c;
            --success-color: #27ae60;
            --warning-color: #f39c12;
            --light-gray: #ecf0f1;
            --dark-gray: #7f8c8d;
            --white: #ffffff;
            --black: #2c3e50;
        }
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            background: linear-gradient(135deg, #2c3e50 0%, #3498db 100%);
            min-height: 100vh; display: flex; justify-content: center; align-items: center;
            padding: 20px; color: var(--black);
        }
        .login-container {
            background: var(--white); padding: 2rem; border-radius: 10px;
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.2); width: 100%; max-width: 450px;
            text-align: center; animation: fadeIn 0.5s ease-in-out;
        }
        @keyframes fadeIn { from { opacity: 0; transform: translateY(20px); } to { opacity: 1; transform: translateY(0); } }
        h2 { color: var(--primary-color); margin-bottom: 1.5rem; font-weight: 600; font-size: 1.8rem; }
        .mode-selector { display: flex; justify-content: center; margin-bottom: 1.5rem; gap: 10px; flex-wrap: wrap; }
        .mode-button { padding: 10px 20px; border: none; border-radius: 50px; cursor: pointer; font-size: 14px; font-weight: 600; transition: all 0.3s ease; text-decoration: none; display: inline-block; }
        .mode-button.vulnerable { background-color: var(--accent-color); color: var(--white); }
        .mode-button.secure { background-color: var(--success-color); color: var(--white); }
        .mode-button.active { box-shadow: 0 0 0 3px rgba(255, 255, 255, 0.5); transform: scale(1.05); }
        .mode-button:hover { opacity: 0.9; }
        .input-group { text-align: left; margin-bottom: 1.2rem; }
        label { display: block; margin-bottom: 8px; color: var(--dark-gray); font-size: 14px; font-weight: 500; }
        input { width: 100%; padding: 14px; border: 1px solid #ddd; border-radius: 8px; box-sizing: border-box; font-size: 16px; transition: all 0.3s ease; background-color: #f9f9f9; }
        input:focus { border-color: var(--secondary-color); outline: none; box-shadow: 0 0 0 3px rgba(52, 152, 219, 0.2); background-color: var(--white); }
        button { width: 100%; padding: 14px; background: linear-gradient(to right, var(--secondary-color), #2980b9); color: var(--white); border: none; border-radius: 8px; cursor: pointer; font-size: 16px; font-weight: 600; transition: all 0.3s ease; margin-top: 1rem; text-transform: uppercase; letter-spacing: 1px; }
        button:hover { background: linear-gradient(to right, #2980b9, var(--secondary-color)); box-shadow: 0 4px 10px rgba(52, 152, 219, 0.3); }
        button:active { transform: scale(0.98); }
        .error { background-color: #fdecea; color: #e74c3c; padding: 12px; border-radius: 8px; font-size: 14px; margin-bottom: 1.5rem; border: 1px solid #fadbd8; text-align: left; }
        .success { background-color: #e8f8f0; color: #27ae60; padding: 12px; border-radius: 8px; font-size: 14px; margin-bottom: 1.5rem; border: 1px solid #d8f3dc; text-align: left; }
        .warning { background-color: #fef5e7; color: #f39c12; padding: 12px; border-radius: 8px; font-size: 14px; margin-bottom: 1.5rem; border: 1px solid #fdebd0; text-align: left; }
        .attack-tools { margin-top: 2rem; display: flex; flex-direction: column; gap: 12px; }
        .attack-button { padding: 12px; background: linear-gradient(to right, var(--accent-color), #c0392b); color: var(--white); border: none; border-radius: 8px; cursor: pointer; font-size: 14px; font-weight: 600; transition: all 0.3s ease; text-transform: uppercase; letter-spacing: 0.5px; }
        .attack-button:hover { background: linear-gradient(to right, #c0392b, var(--accent-color)); box-shadow: 0 4px 10px rgba(231, 76, 60, 0.3); }
        .mode-info { font-size: 12px; color: var(--dark-gray); margin-top: 1.5rem; text-align: left; padding: 12px; background-color: var(--light-gray); border-radius: 8px; }
        .mode-info p { margin-bottom: 5px; }
        .divider { height: 1px; background-color: #eee; margin: 1.5rem 0; }
        .flag-hint { font-size: 12px; color: var(--dark-gray); margin-top: 1rem; text-align: left; padding: 10px; background-color: #fff9c4; border-radius: 8px; border: 1px solid #ffd54f; }
        @media (max-width: 600px) {
            .login-container { padding: 1.5rem; }
            h2 { font-size: 1.5rem; }
            .mode-selector { flex-direction: column; }
            .mode-button { width: 100%; }
        }
    </style>
</head>
<body>
    <div class="login-container">
        <h2>Cybersecurity Lab</h2>
        <div class="mode-selector">
            <a href="/?mode=vulnerable" class="mode-button vulnerable {% if mode == 'vulnerable' %}active{% endif %}">Vulnerable Mode</a>
            <a href="/?mode=secure" class="mode-button secure {% if mode == 'secure' %}active{% endif %}">Secure Mode</a>
        </div>
        <div class="divider"></div>
        {% if mode == 'vulnerable' %}
            <div class="warning"><strong>WARNING:</strong> Vulnerable Mode is enabled. This mode contains intentional security flaws for testing purposes.</div>
        {% else %}
            <div class="success"><strong>Secure Mode</strong> is enabled. All security features are active.</div>
        {% endif %}
        {% if error %}
            <div class="error">{{ error }}</div>
        {% endif %}
        <form method="POST">
            {% if mode == 'secure' %}
                <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
            {% endif %}
            <div class="input-group">
                <label for="username">Username</label>
                <input type="text" id="username" name="username" placeholder="Enter your username" required>
            </div>
            <div class="input-group">
                <label for="password">Password</label>
                <input type="password" id="password" name="password" placeholder="Enter your password" required>
            </div>
            <button type="submit">Sign In</button>
        </form>
        <div class="divider"></div>
        <div class="flag-hint"><p><strong>CTF Hint:</strong> Check the source code for a hidden flag!</p></div>
        <div class="attack-tools">
            <h3 style="color: var(--primary-color); margin-bottom: 0.5rem; font-size: 1rem;">Attack Simulation Tools</h3>
            <form action="{{ url_for('simulate_brute_force_route') }}?mode={{ mode }}" method="POST">
                <button type="submit" class="attack-button">Simulate Brute-Force Attack</button>
            </form>
            <form action="{{ url_for('simulate_csrf_attack_route') }}?mode={{ mode }}" method="POST">
                <button type="submit" class="attack-button">Simulate CSRF Attack</button>
            </form>
            <form action="{{ url_for('simulate_session_hijacking_route') }}?mode={{ mode }}" method="POST">
                <button type="submit" class="attack-button">Simulate Session Hijacking</button>
            </form>
        </div>
        <div class="mode-info">
            <p><strong>Current Mode:</strong> {{ mode.upper() }}</p>
            <p><strong>Features:</strong> {{ features }}</p>
        </div>
    </div>
</body>
</html>
'''

DASHBOARD_PAGE = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <meta name="description" content="Cybersecurity Lab - Dashboard">
    <title>Cybersecurity Lab - Dashboard</title>
    <style>
        :root {
            --primary-color: #2c3e50; --secondary-color: #3498db; --accent-color: #e74c3c;
            --success-color: #27ae60; --warning-color: #f39c12; --light-gray: #ecf0f1;
            --dark-gray: #7f8c8d; --white: #ffffff; --black: #2c3e50;
        }
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: var(--light-gray); min-height: 100vh; display: flex; flex-direction: column; color: var(--black); }
        .navbar { background: linear-gradient(to right, var(--primary-color), var(--secondary-color)); color: var(--white); padding: 1rem 2rem; display: flex; justify-content: space-between; align-items: center; box-shadow: 0 2px 10px rgba(0, 0, 0, 0.1); flex-wrap: wrap; gap: 10px; }
        .navbar-brand { font-weight: 700; font-size: 1.3rem; text-shadow: 1px 1px 2px rgba(0, 0, 0, 0.2); }
        .navbar-links { display: flex; gap: 10px; flex-wrap: wrap; }
        .navbar a { color: var(--white); text-decoration: none; background: rgba(255, 255, 255, 0.2); padding: 8px 15px; border-radius: 50px; transition: all 0.3s ease; font-size: 0.9rem; font-weight: 500; }
        .navbar a:hover { background: rgba(255, 255, 255, 0.3); transform: translateY(-2px); }
        .main-content { flex: 1; display: flex; justify-content: center; align-items: center; padding: 20px; }
        .welcome-container { background: var(--white); padding: 2.5rem; border-radius: 12px; box-shadow: 0 10px 30px rgba(0, 0, 0, 0.1); text-align: center; width: 100%; max-width: 700px; animation: fadeIn 0.5s ease-in-out; }
        @keyframes fadeIn { from { opacity: 0; transform: translateY(20px); } to { opacity: 1; transform: translateY(0); } }
        h1 { color: var(--primary-color); margin-bottom: 1rem; font-weight: 600; font-size: 2rem; }
        p { color: var(--dark-gray); line-height: 1.8; font-size: 1rem; }
        .status-badge { display: inline-block; background: linear-gradient(to right, #a8e6cf, #27ae60); color: var(--white); padding: 8px 16px; border-radius: 50px; font-size: 0.85rem; font-weight: 600; margin-bottom: 1rem; box-shadow: 0 2px 5px rgba(39, 174, 96, 0.3); }
        .mode-badge { display: inline-block; background: linear-gradient(to right, #85c1e9, #3498db); color: var(--white); padding: 8px 16px; border-radius: 50px; font-size: 0.85rem; font-weight: 600; margin-bottom: 1rem; box-shadow: 0 2px 5px rgba(52, 152, 219, 0.3); }
        .flag-section { margin: 1.5rem 0; padding: 15px; background-color: #e8f5e9; border-radius: 8px; border: 2px solid #a5d6a7; text-align: center; box-shadow: 0 4px 10px rgba(39, 174, 96, 0.2); }
        .flag-section h3 { color: var(--success-color); margin-bottom: 0.5rem; font-size: 1.2rem; }
        .flag-section p { font-size: 1rem; color: var(--primary-color); font-weight: bold; font-family: monospace; word-break: break-all; }
        .session-info { font-size: 0.95rem; color: var(--dark-gray); margin-top: 1.5rem; padding: 15px; background-color: rgba(52, 152, 219, 0.05); border-radius: 8px; border: 1px solid rgba(52, 152, 219, 0.2); }
        .security-info { margin-top: 2rem; text-align: left; font-size: 0.95rem; color: var(--dark-gray); padding: 15px; background-color: rgba(231, 76, 60, 0.05); border-radius: 8px; border: 1px solid rgba(231, 76, 60, 0.2); }
        .security-info h3 { color: var(--primary-color); margin-bottom: 1rem; font-size: 1.1rem; border-bottom: 2px solid var(--secondary-color); padding-bottom: 0.5rem; }
        .security-info ul { padding-left: 20px; margin: 0; }
        .security-info li { margin-bottom: 0.75rem; padding-left: 5px; border-left: 3px solid var(--secondary-color); }
        .divider { height: 1px; background-color: #eee; margin: 1.5rem auto; width: 80%; }
        @media (max-width: 768px) {
            .navbar { padding: 1rem; flex-direction: column; align-items: flex-start; }
            .navbar-brand { margin-bottom: 10px; }
            .navbar-links { width: 100%; justify-content: space-between; }
            .navbar a { padding: 6px 12px; font-size: 0.85rem; }
            .welcome-container { padding: 1.5rem; }
            h1 { font-size: 1.5rem; }
            .security-info { font-size: 0.9rem; }
        }
        @media (max-width: 480px) {
            .welcome-container { padding: 1rem; }
            h1 { font-size: 1.3rem; }
            p { font-size: 0.9rem; }
            .security-info ul { padding-left: 15px; }
        }
    </style>
</head>
<body>
    <div class="navbar">
        <div class="navbar-brand">Cybersecurity Lab v1.0</div>
        <div class="navbar-links">
            <a href="{{ url_for('dashboard', mode='vulnerable') }}" class="{% if mode == 'vulnerable' %}active{% endif %}">Vulnerable Mode</a>
            <a href="{{ url_for('dashboard', mode='secure') }}" class="{% if mode == 'secure' %}active{% endif %}">Secure Mode</a>
            <a href="{{ url_for('logout') }}">Logout</a>
        </div>
    </div>
    <div class="main-content">
        <div class="welcome-container">
            <div class="status-badge">AUTHENTICATED</div>
            <div class="mode-badge">{{ mode.upper() }} MODE</div>
            <h1>Welcome, {{ username }}!</h1>
            <p>You have successfully accessed the Cybersecurity Lab dashboard. Test vulnerabilities and defenses in different modes.</p>
            <div class="flag-section">
                <h3>CTF Session Flag:</h3>
                <p>{{ session_flag }}</p>
            </div>
            <div class="divider"></div>
            <div class="session-info">
                <p><strong>Last login:</strong> {{ login_time }}</p>
                <p><strong>Session expires in:</strong> {{ session_timeout }} minutes</p>
            </div>
            <div class="divider"></div>
            <div class="security-info">
                <h3>Security Features (Current Mode):</h3>
                <ul>
                    {% for feature in security_features %}
                        <li>{{ feature }}</li>
                    {% endfor %}
                </ul>
            </div>
        </div>
    </div>
</body>
</html>
'''

# Helper function to get security features for the current mode
def get_security_features(mode):
    if mode == LAB_MODE['VULNERABLE']:
        return [
            "Plaintext password storage (Vulnerable)",
            "No rate limiting (Vulnerable)",
            "No CSRF protection (Vulnerable)",
            "No secure headers (Vulnerable)",
            "Session fixation vulnerability (Vulnerable)"
        ]
    else:
        return [
            "Password hashing (Secure)",
            "Rate limiting enabled (Secure)",
            "CSRF protection enabled (Secure)",
            "Secure headers enabled (Secure)",
            "Session regeneration (Secure)"
        ]

# Helper function to get user data based on mode
def get_user_data(mode):
    if mode == LAB_MODE['VULNERABLE']:
        return USER_DATA_VULNERABLE
    else:
        return USER_DATA_SECURE

# Routes
@app.route('/', methods=['GET', 'POST'])
def login():
    mode = request.args.get('mode', DEFAULT_MODE)
    error = None
    user_data = get_user_data(mode)

    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        ip = request.remote_addr
        logging.info(f"Login attempt from IP: {ip}, Username: {username}, Mode: {mode}")

        if mode == LAB_MODE['VULNERABLE']:
            if username == user_data['username'] and password == user_data['password']:
                session.permanent = True
                session['logged_in'] = True
                session['username'] = username
                session['login_time'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                session['mode'] = mode
                logging.info(f"Successful login from IP: {ip}, Username: {username}, Mode: {mode}")
                return redirect(url_for('dashboard', mode=mode))
            else:
                error = 'Invalid username or password'
                logging.warning(f"Failed login attempt from IP: {ip}, Username: {username}, Mode: {mode}")
                # Logging-only detection: surfaces brute-force patterns without blocking anything,
                # since Vulnerable Mode is intentionally left open to demonstrate the flaw.
                detect_vulnerable_mode_brute_force(ip, username)
        else:
            # FIX: Enforce the CSRF token that the form already renders.
            # Previously the hidden csrf_token field was never checked against the session,
            # so it provided no real protection.
            submitted_csrf = request.form.get('csrf_token')
            if not submitted_csrf or submitted_csrf != session.get('csrf_token'):
                logging.warning(f"CSRF token validation failed for IP: {ip}")
                abort(403, description="CSRF token validation failed")

            now = datetime.now()
            # FIX: Guard the shared login_attempts dict with a lock so concurrent/threaded
            # requests can't race past the attempt-count check (important once real brute-force
            # tools fire many requests in parallel).
            with login_attempts_lock:
                if ip not in login_attempts:
                    login_attempts[ip] = []
                else:
                    login_attempts[ip] = [
                        attempt for attempt in login_attempts[ip]
                        if now - attempt < LOGIN_ATTEMPT_WINDOW
                    ]

                if len(login_attempts[ip]) >= MAX_LOGIN_ATTEMPTS:
                    logging.warning(f"Rate limit exceeded for IP: {ip}")
                    response = make_response(render_template_string(
                        LOGIN_PAGE,
                        error=f'Too many failed attempts. Try again later. Flag: {BRUTE_FORCE_FLAG}',
                        mode=mode,
                        features=", ".join(get_security_features(mode)),
                        csrf_token=generate_csrf_token if mode == LAB_MODE['SECURE'] else None))
                    # FIX: Return 429 instead of 200 so the response correctly signals throttling.
                    response.status_code = 429
                    return response

                if username == user_data['username'] and check_password_hash(user_data['password'], password):
                    session.permanent = True
                    session['logged_in'] = True
                    session['username'] = username
                    session['login_time'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    session['mode'] = mode
                    login_attempts[ip] = []
                    logging.info(f"Successful login from IP: {ip}, Username: {username}, Mode: {mode}")
                    return redirect(url_for('dashboard', mode=mode))
                else:
                    login_attempts[ip].append(now)
                    remaining_attempts = MAX_LOGIN_ATTEMPTS - len(login_attempts[ip])
                    if remaining_attempts > 0:
                        error = f'Invalid username or password. {remaining_attempts} attempts remaining.'
                    else:
                        error = f'Too many failed attempts. Try again later. Flag: {BRUTE_FORCE_FLAG}'
                    logging.warning(f"Failed login attempt from IP: {ip}, Username: {username}, Mode: {mode}")

    features = ", ".join(get_security_features(mode))
    return render_template_string(LOGIN_PAGE,
                                 error=error,
                                 mode=mode,
                                 features=features,
                                 csrf_token=generate_csrf_token if mode == LAB_MODE['SECURE'] else None)

@app.route('/dashboard')
def dashboard():
    if not session.get('logged_in'):
        mode = request.args.get('mode', DEFAULT_MODE)
        logging.warning(f"Unauthorized access attempt to dashboard from IP: {request.remote_addr}, Mode: {mode}")
        return redirect(url_for('login', mode=mode))

    mode = request.args.get('mode', session.get('mode', DEFAULT_MODE))
    session['mode'] = mode
    login_time = datetime.strptime(session.get('login_time'), "%Y-%m-%d %H:%M:%S")
    session_timeout = int((app.permanent_session_lifetime - (datetime.now() - login_time)).total_seconds() / 60)
    security_features = get_security_features(mode)

    return render_template_string(DASHBOARD_PAGE,
                                 username=session.get('username'),
                                 login_time=session.get('login_time'),
                                 session_timeout=max(0, session_timeout),
                                 mode=mode,
                                 security_features=security_features,
                                 session_flag=SESSION_FLAG)

@app.route('/logout')
def logout():
    ip = request.remote_addr
    username = session.get('username', 'unknown')
    mode = session.get('mode', 'unknown')
    logging.info(f"Logout from IP: {ip}, Username: {username}, Mode: {mode}")
    session.clear()
    mode = request.args.get('mode', DEFAULT_MODE)
    return redirect(url_for('login', mode=mode))

# Error handlers
@app.errorhandler(403)
def csrf_error(e):
    mode = request.args.get('mode', DEFAULT_MODE)
    return render_template_string('''
        <!DOCTYPE html>
        <html>
        <head>
            <title>Error</title>
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <style>
                body { font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; text-align: center; padding: 50px 20px; background-color: #f4f7f6; color: #2c3e50; }
                .error-container { background: white; padding: 2rem; border-radius: 10px; box-shadow: 0 4px 15px rgba(0, 0, 0, 0.1); max-width: 500px; margin: 0 auto; }
                .error { color: #e74c3c; font-weight: 600; margin: 1rem 0; }
                a { color: #3498db; text-decoration: none; font-weight: 600; }
                a:hover { text-decoration: underline; }
            </style>
        </head>
        <body>
            <div class="error-container">
                <h1>403 Forbidden</h1>
                <p class="error">{{ description }}</p>
                <p><a href="/?mode={{ mode }}">Return to login</a></p>
            </div>
        </body>
        </html>
    ''', description=e.description, mode=mode), 403

@app.errorhandler(429)
def ratelimit_error(e):
    mode = request.args.get('mode', DEFAULT_MODE)
    return render_template_string('''
        <!DOCTYPE html>
        <html>
        <head>
            <title>Error</title>
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <style>
                body { font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; text-align: center; padding: 50px 20px; background-color: #f4f7f6; color: #2c3e50; }
                .error-container { background: white; padding: 2rem; border-radius: 10px; box-shadow: 0 4px 15px rgba(0, 0, 0, 0.1); max-width: 500px; margin: 0 auto; }
                .error { color: #f39c12; font-weight: 600; margin: 1rem 0; }
                a { color: #3498db; text-decoration: none; font-weight: 600; }
                a:hover { text-decoration: underline; }
            </style>
        </head>
        <body>
            <div class="error-container">
                <h1>429 Too Many Requests</h1>
                <p class="error">{{ description }}</p>
                <p><a href="/?mode={{ mode }}">Return to login</a></p>
            </div>
        </body>
        </html>
    ''', description=e.description, mode=mode), 429

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8081, debug=True)
