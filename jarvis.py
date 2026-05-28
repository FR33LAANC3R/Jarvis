#!/usr/bin/env python3
"""
J.A.R.V.I.S  —  desktop edition (full powers)

A voice assistant that actually controls your Windows PC. The intelligence is a
tool-use loop: Gemini decides which real actions to take from plain language.
You don't hardcode behaviors — you give it powers and describe what you want.

POWERS:
  • launch_app / open_url / search_youtube  — open programs, sites, videos
  • detect_apps                             — auto-scan THIS pc for installed apps & Steam games
  • set_volume / change_volume / media_key  — system & media control
  • window_action                           — minimize/maximize/close/switch
  • type_text / press_hotkey                — type and send keystrokes for you
  • screenshot                              — grab the screen
  • web_search                              — look things up online
  • system_status                           — battery, time, etc.

See the SETUP section at the bottom of this file, or the README.
"""

import os
import sys
import json
import time
import datetime
import subprocess
import webbrowser
import urllib.parse
import urllib.request
import glob
import re
from pathlib import Path

# ---------- required ----------
try:
    import google.generativeai as genai
except ImportError:
    sys.exit("Missing dependency. Run:  pip install google-generativeai")

# ---------- optional (graceful degrade) ----------
def _try(name):
    try:
        return __import__(name), True
    except Exception:
        return None, False

sr, HAVE_STT = _try("speech_recognition")
pyttsx3, HAVE_TTS = _try("pyttsx3")
pyautogui, HAVE_GUI = _try("pyautogui")

IS_WIN = os.name == "nt"
HERE = Path(__file__).resolve().parent
APPS_FILE = HERE / "apps.json"
MODEL = "gemini-2.5-flash"

SYSTEM_PROMPT = """You are JARVIS, a capable, composed personal assistant that controls the user's Windows PC.
You are spoken aloud: keep replies short and natural, a sentence or two, no lists, no markdown, no emojis.

You have TOOLS that take real action. When the user wants something done, USE them — don't just say you will.
Reason about intent: "let's game" might mean launching a game plus opening gameplay; "let's stream" usually
means OBS; "put on music" means opening a music app; "too loud" means lowering volume. Chain multiple tool
calls when sensible. After acting, confirm crisply ("Done — OBS is up.").

You can only launch apps in the known-apps list given to you. If an app isn't known, suggest the user run
"find my apps" so you can detect it, or add it to apps.json. Never invent a launch path. For math use LaTeX.
A dry quip now and then is welcome; never be servile."""


# ======================================================================
# APP REGISTRY
# ======================================================================
DEFAULT_APPS = {
    "notepad": "notepad", "calculator": "calc", "explorer": "explorer",
    "spotify": "spotify", "discord": "discord",
}

def _read_json() -> dict:
    """Read raw apps.json. Returns the new sectioned format dict, or {} if missing."""
    if not APPS_FILE.exists():
        return {}
    try:
        raw = json.loads(APPS_FILE.read_text(encoding="utf-8"))
    except Exception:
        print("apps.json malformed; treating as empty.")
        return {}
    # migrate flat (legacy) format -> sectioned, preserving user entries as "custom"
    if not isinstance(raw, dict):
        return {}
    if "custom" in raw or "detected" in raw:
        return raw
    flat = {k: v for k, v in raw.items() if not k.startswith("_") and k not in DEFAULT_APPS}
    return {"custom": flat, "detected": {}}

def load_apps() -> dict:
    """Merge defaults + detected + custom, with custom taking priority. Custom always wins."""
    data = _read_json()
    merged = dict(DEFAULT_APPS)
    merged.update(data.get("detected", {}))
    merged.update(data.get("custom", {}))     # custom overrides detection
    return merged

def save_apps_sectioned(custom: dict, detected: dict):
    """Write apps.json keeping the two sections + a comment."""
    payload = {
        "_comment": "Edit 'custom' freely - your entries are never overwritten. 'detected' is rebuilt when you say 'find my apps'.",
        "custom": custom,
        "detected": detected,
    }
    APPS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")

APPS = load_apps()


# ======================================================================
# TOOL: auto-detect installed apps + Steam games (runs on the user's PC)
# ======================================================================
def detect_apps() -> str:
    if not IS_WIN:
        return "App detection only runs on Windows."
    detected = {}

    def add(name, target):
        if not name or not target:
            return
        n = name.lower().strip()
        n = re.sub(r"\s*\(.*?\)|\s*-\s*shortcut|\.exe$", "", n).strip()
        if 1 <= len(n) <= 50 and n not in detected:
            detected[n] = target

    # 1) Start Menu shortcuts (most installed programs)
    for base in [os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
                 os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs")]:
        for lnk in glob.glob(os.path.join(base, "**", "*.lnk"), recursive=True):
            add(Path(lnk).stem, lnk)

    # 2) Steam library
    steam = next((p for p in [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"]
                  if os.path.isdir(p)), None)
    if steam:
        add("steam", os.path.join(steam, "steam.exe"))
        libs = [os.path.join(steam, "steamapps")]
        vdf = os.path.join(steam, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            try:
                txt = open(vdf, encoding="utf-8", errors="ignore").read()
                for m in re.findall(r'"path"\s*"([^"]+)"', txt):
                    libs.append(os.path.join(m.replace("\\\\", "\\"), "steamapps"))
            except Exception:
                pass
        for lib in libs:
            for mani in glob.glob(os.path.join(lib, "appmanifest_*.acf")):
                try:
                    t = open(mani, encoding="utf-8", errors="ignore").read()
                    appid = re.search(r'"appid"\s*"(\d+)"', t)
                    nm = re.search(r'"name"\s*"([^"]+)"', t)
                    if appid and nm:
                        add(nm.group(1), f"steam://rungameid/{appid.group(1)}")
                except Exception:
                    pass

    # 3) Epic Games launcher + installed Epic games
    epic_manifests = os.path.expandvars(r"%ProgramData%\Epic\EpicGamesLauncher\Data\Manifests")
    if os.path.isdir(epic_manifests):
        add("epic games", r"com.epicgames.launcher://store")
        for mf in glob.glob(os.path.join(epic_manifests, "*.item")):
            try:
                j = json.loads(open(mf, encoding="utf-8", errors="ignore").read())
                name = j.get("DisplayName") or j.get("AppName")
                ns, item, app = j.get("CatalogNamespace"), j.get("CatalogItemId"), j.get("AppName")
                if name and ns and item and app:
                    add(name, f"com.epicgames.launcher://apps/{ns}%3A{item}%3A{app}?action=launch&silent=true")
            except Exception:
                pass

    # 4) Riot Games (Valorant, League) — launcher only; the launcher picks the game
    for p in [r"C:\Riot Games\Riot Client\RiotClientServices.exe",
              r"C:\Program Files\Riot Games\Riot Client\RiotClientServices.exe"]:
        if os.path.isfile(p):
            add("riot client", p)
            add("valorant", f'"{p}" --launch-product=valorant --launch-patchline=live')
            add("league of legends", f'"{p}" --launch-product=league_of_legends --launch-patchline=live')
            break

    # 5) Battle.net launcher + games via URI
    for p in [r"C:\Program Files (x86)\Battle.net\Battle.net Launcher.exe",
              r"C:\Program Files\Battle.net\Battle.net Launcher.exe"]:
        if os.path.isfile(p):
            add("battle.net", p)
            for nm, code in [("overwatch","Pro"),("world of warcraft","WoW"),("diablo iv","Fen"),
                             ("hearthstone","WTCG"),("starcraft ii","S2"),("call of duty","ZEUS")]:
                add(nm, f"battlenet://{code}")
            break

    # 6) Microsoft Store apps (UWP) — via shell:AppsFolder
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             "Get-StartApps | ConvertTo-Json -Compress"],
            stderr=subprocess.DEVNULL, timeout=15).decode("utf-8", errors="ignore")
        apps = json.loads(out) if out.strip() else []
        if isinstance(apps, dict):
            apps = [apps]
        for a in apps:
            name = a.get("Name"); aumid = a.get("AppID")
            if name and aumid:
                add(name, f"explorer.exe shell:AppsFolder\\{aumid}")
    except Exception:
        pass

    # 7) Installed program registry (catches things without Start Menu entries)
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
                        r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
                try:
                    k = winreg.OpenKey(root, sub)
                except OSError:
                    continue
                i = 0
                while True:
                    try:
                        sk = winreg.OpenKey(k, winreg.EnumKey(k, i)); i += 1
                    except OSError:
                        break
                    try:
                        name, _ = winreg.QueryValueEx(sk, "DisplayName")
                        loc, _ = winreg.QueryValueEx(sk, "InstallLocation")
                        if name and loc and os.path.isdir(loc):
                            # find the most likely main .exe
                            exes = [e for e in glob.glob(os.path.join(loc, "*.exe"))
                                    if "unins" not in e.lower() and "setup" not in e.lower()]
                            if exes:
                                add(name, exes[0])
                    except Exception:
                        pass
    except Exception:
        pass

    # Save: keep existing custom entries untouched, replace only detected
    data = _read_json()
    save_apps_sectioned(data.get("custom", {}), detected)

    # Refresh in-memory APPS so launches work immediately without restart
    APPS.clear()
    APPS.update(load_apps())
    return f"Detected {len(detected)} apps and games. Custom entries kept intact. Try launching any of them."


# ======================================================================
# TOOLS: launching & web
# ======================================================================
def open_url(url: str) -> str:
    if not url.startswith(("http://", "https://", "steam://")):
        url = "https://" + url
    webbrowser.open(url)
    return f"Opened {url}"

def search_youtube(query: str) -> str:
    webbrowser.open("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query))
    return f"Searching YouTube for {query}"

def launch_app(name: str) -> str:
    key = name.strip().lower()
    cmd = APPS.get(key)
    if not cmd:
        m = [k for k in APPS if key in k or k in key]
        if len(m) == 1:
            key, cmd = m[0], APPS[m[0]]
        elif len(m) > 1:
            return "Several match: " + ", ".join(m[:6]) + ". Which one?"
        else:
            return f"I don't know '{name}'. Say 'find my apps' to detect it, or add it to apps.json."
    try:
        if str(cmd).startswith("steam://"):
            webbrowser.open(cmd)
        else:
            subprocess.Popen(cmd, shell=True)
        return f"Launched {key}"
    except Exception as e:
        return f"Couldn't launch {key}: {e}"

def list_apps() -> str:
    return "Known apps: " + ", ".join(sorted(APPS)[:60])

def web_search(query: str) -> str:
    """Lightweight search via DuckDuckGo's instant-answer API (no key needed)."""
    try:
        u = "https://api.duckduckgo.com/?q=" + urllib.parse.quote(query) + "&format=json&no_html=1"
        req = urllib.request.Request(u, headers={"User-Agent": "Jarvis"})
        data = json.loads(urllib.request.urlopen(req, timeout=8).read())
        ans = data.get("AbstractText") or data.get("Answer")
        if ans:
            return ans[:500]
        for t in data.get("RelatedTopics", []):
            if isinstance(t, dict) and t.get("Text"):
                return t["Text"][:500]
        open_url("https://duckduckgo.com/?q=" + urllib.parse.quote(query))
        return f"No quick answer, so I opened a search for {query}."
    except Exception:
        open_url("https://duckduckgo.com/?q=" + urllib.parse.quote(query))
        return f"Opened a web search for {query}."


# ======================================================================
# TOOLS: system / media / volume
# ======================================================================
def _press(key):
    if HAVE_GUI:
        pyautogui.press(key)
        return True
    return False

def media_key(action: str) -> str:
    mapping = {
        "play": "playpause", "pause": "playpause", "playpause": "playpause",
        "next": "nexttrack", "previous": "prevtrack", "prev": "prevtrack",
        "stop": "stop", "mute": "volumemute",
    }
    k = mapping.get(action.lower())
    if k and _press(k):
        return f"Sent media {action}."
    return "Media control needs pyautogui installed."

def change_volume(direction: str, steps: int = 5) -> str:
    if not HAVE_GUI:
        return "Volume control needs pyautogui installed."
    key = "volumeup" if direction.lower().startswith("up") else "volumedown"
    for _ in range(max(1, min(steps, 50))):
        pyautogui.press(key)
    return f"Volume {direction}."

def set_volume(level: int) -> str:
    if not HAVE_GUI:
        return "Volume control needs pyautogui installed."
    for _ in range(50):
        pyautogui.press("volumedown")
    for _ in range(round(max(0, min(100, level)) / 2)):
        pyautogui.press("volumeup")
    return f"Volume set to about {level} percent."


# ======================================================================
# TOOLS: window control, typing, screenshot
# ======================================================================
def window_action(action: str) -> str:
    if not HAVE_GUI:
        return "Window control needs pyautogui installed."
    a = action.lower()
    try:
        if a == "minimize":
            pyautogui.hotkey("win", "down"); pyautogui.hotkey("win", "down")
        elif a == "maximize":
            pyautogui.hotkey("win", "up")
        elif a == "close":
            pyautogui.hotkey("alt", "f4")
        elif a in ("switch", "next"):
            pyautogui.hotkey("alt", "tab")
        elif a == "desktop":
            pyautogui.hotkey("win", "d")
        else:
            return f"Unknown window action '{action}'."
        return f"Window: {action}."
    except Exception as e:
        return f"Couldn't {action}: {e}"

def type_text(text: str) -> str:
    if not HAVE_GUI:
        return "Typing needs pyautogui installed."
    time.sleep(0.4)
    pyautogui.typewrite(text, interval=0.01)
    return "Typed it."

def press_hotkey(keys: str) -> str:
    if not HAVE_GUI:
        return "Hotkeys need pyautogui installed."
    parts = [k.strip() for k in re.split(r"[+\s,]+", keys) if k.strip()]
    try:
        pyautogui.hotkey(*parts)
        return f"Pressed {keys}."
    except Exception as e:
        return f"Couldn't press {keys}: {e}"

def screenshot() -> str:
    if not HAVE_GUI:
        return "Screenshots need pyautogui installed."
    p = HERE / f"screenshot_{int(time.time())}.png"
    pyautogui.screenshot(str(p))
    return f"Saved screenshot to {p.name}."

def system_status() -> str:
    now = datetime.datetime.now().strftime("%A %I:%M %p")
    batt = ""
    try:
        import psutil
        b = psutil.sensors_battery()
        if b:
            batt = f", battery {int(b.percent)} percent{' charging' if b.power_plugged else ''}"
    except Exception:
        pass
    return f"It's {now}{batt}."


# ======================================================================
# TOOL DECLARATIONS
# ======================================================================
TOOLS = [
    {"name": "launch_app", "description": "Launch a program or game by friendly name (obs, steam, a game title). Only known apps work.",
     "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "detect_apps", "description": "Scan this PC for installed apps and Steam games and save them so they can be launched. Use when the user says find/detect/scan my apps or asks for something not yet known.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "open_url", "description": "Open any website in the browser.",
     "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "search_youtube", "description": "Open YouTube search results for a query (videos, gameplay, music, tutorials).",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "web_search", "description": "Look something up online and get a short factual answer.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "list_apps", "description": "List apps Jarvis currently knows how to launch.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "change_volume", "description": "Turn system volume up or down by a number of steps.",
     "parameters": {"type": "object", "properties": {"direction": {"type": "string", "description": "'up' or 'down'"}, "steps": {"type": "integer"}}, "required": ["direction"]}},
    {"name": "set_volume", "description": "Set system volume to an absolute level 0-100.",
     "parameters": {"type": "object", "properties": {"level": {"type": "integer"}}, "required": ["level"]}},
    {"name": "media_key", "description": "Control media playback: play, pause, next, previous, stop, mute.",
     "parameters": {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]}},
    {"name": "window_action", "description": "Control the active window: minimize, maximize, close, switch, desktop.",
     "parameters": {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]}},
    {"name": "type_text", "description": "Type text into whatever is focused (search box, document, chat).",
     "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "press_hotkey", "description": "Press a keyboard shortcut like 'ctrl s' or 'alt tab'.",
     "parameters": {"type": "object", "properties": {"keys": {"type": "string"}}, "required": ["keys"]}},
    {"name": "screenshot", "description": "Take a screenshot and save it.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "system_status", "description": "Report time and battery.",
     "parameters": {"type": "object", "properties": {}}},
]

DISPATCH = {
    "launch_app": launch_app, "detect_apps": detect_apps, "open_url": open_url,
    "search_youtube": search_youtube, "web_search": web_search, "list_apps": list_apps,
    "change_volume": change_volume, "set_volume": set_volume, "media_key": media_key,
    "window_action": window_action, "type_text": type_text, "press_hotkey": press_hotkey,
    "screenshot": screenshot, "system_status": system_status,
}


# ======================================================================
# BRAIN
# ======================================================================
def configure_gemini(key: str) -> bool:
    """Configure Gemini with a key. Returns True on success."""
    if not key or not key.strip():
        return False
    try:
        genai.configure(api_key=key.strip())
        return True
    except Exception:
        return False

def build_chat():
    return genai.GenerativeModel(
        MODEL,
        system_instruction=SYSTEM_PROMPT + "\n\nCurrently " + list_apps(),
        tools=[{"function_declarations": TOOLS}],
    ).start_chat()


# ======================================================================
# WINDOWED UI  (PyWebView + HTML)
# ======================================================================
SETTINGS_FILE = HERE / "settings.json"
APP_VERSION = "0.4.0"

def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def save_settings(s: dict):
    SETTINGS_FILE.write_text(json.dumps(s, indent=2), encoding="utf-8")


class Api:
    """Bridge between the HTML UI (JS) and Python. JS calls pywebview.api.<method>()."""
    def __init__(self):
        self.chat = None
        self.settings = load_settings()
        # try saved key, then env var
        key = self.settings.get("gemini_key") or os.environ.get("GEMINI_API_KEY", "")
        if key and configure_gemini(key):
            try: self.chat = build_chat()
            except Exception: self.chat = None

    # ---- settings ----
    def get_settings(self):
        return {
            "has_key": bool(self.settings.get("gemini_key") or os.environ.get("GEMINI_API_KEY")),
            "voice_out": self.settings.get("voice_out", True),
            "wake_word": self.settings.get("wake_word", False),
            "voice_rate": self.settings.get("voice_rate", 1.04),
            "voice_pitch": self.settings.get("voice_pitch", 0.85),
            "voice_name": self.settings.get("voice_name", ""),
            "update_url": self.settings.get("update_url", ""),
            "version": APP_VERSION,
        }

    def save_key(self, key: str):
        if not configure_gemini(key):
            return {"ok": False, "error": "That key didn't work. Double-check it from aistudio.google.com."}
        self.settings["gemini_key"] = key.strip()
        save_settings(self.settings)
        try:
            self.chat = build_chat()
        except Exception as e:
            return {"ok": False, "error": f"Saved, but couldn't start chat: {e}"}
        return {"ok": True}

    def update_setting(self, name: str, value):
        self.settings[name] = value
        save_settings(self.settings)
        return {"ok": True}

    def clear_chat(self):
        if self.chat is not None:
            try: self.chat = build_chat()
            except Exception: pass
        return {"ok": True}

    # ---- the brain ----
    def ask(self, text: str):
        """Send a message through the tool loop. Returns {reply, actions: [tool calls]}."""
        if not self.chat:
            return {"reply": "I need a Gemini API key first — open Settings and add one.", "actions": []}
        try:
            resp = self.chat.send_message(text)
            actions = []
            for _ in range(8):
                calls = [p.function_call for p in resp.candidates[0].content.parts
                         if getattr(p, "function_call", None) and p.function_call.name]
                if not calls:
                    break
                results = []
                for fc in calls:
                    fn = DISPATCH.get(fc.name)
                    args = dict(fc.args) if fc.args else {}
                    out = fn(**args) if fn else f"unknown tool {fc.name}"
                    actions.append({"tool": fc.name, "args": args, "result": out})
                    results.append(genai.protos.Part(function_response=genai.protos.FunctionResponse(
                        name=fc.name, response={"result": out})))
                resp = self.chat.send_message(results)
            reply = "".join(p.text for p in resp.candidates[0].content.parts
                              if getattr(p, "text", None)).strip() or "Done."
            return {"reply": reply, "actions": actions}
        except Exception as e:
            return {"reply": f"I hit a snag: {e}", "actions": []}

    # ---- self-updater ----
    def set_update_url(self, url: str):
        self.settings["update_url"] = url.strip()
        save_settings(self.settings)
        return {"ok": True}

    def check_for_updates(self):
        """Download the latest jarvis.py from update_url and replace this file.
        The user supplies the URL — usually a 'raw' GitHub file. We require https
        and basic sanity-check the file is actually Python before swapping."""
        url = self.settings.get("update_url", "").strip()
        if not url:
            return {"ok": False, "error": "No update URL set. Paste one in Settings → Updates."}
        if not url.lower().startswith("https://"):
            return {"ok": False, "error": "Update URL must start with https:// for safety."}
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Jarvis-Updater"})
            with urllib.request.urlopen(req, timeout=20) as r:
                new_code = r.read().decode("utf-8", errors="replace")
        except Exception as e:
            return {"ok": False, "error": f"Couldn't download: {e}"}

        # Sanity checks: looks like Python, has expected anchors, not absurdly small
        if len(new_code) < 5000:
            return {"ok": False, "error": "Downloaded file is suspiciously small. Aborted."}
        if "def main(" not in new_code or "class Api" not in new_code:
            return {"ok": False, "error": "Downloaded file doesn't look like Jarvis. Aborted."}
        try:
            compile(new_code, "downloaded_jarvis.py", "exec")
        except SyntaxError as e:
            return {"ok": False, "error": f"Downloaded file has syntax errors: {e}"}

        # Extract remote version if present (best-effort)
        m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', new_code)
        new_ver = m.group(1) if m else "unknown"
        if new_ver == APP_VERSION:
            return {"ok": True, "no_change": True, "version": new_ver,
                    "message": f"You're already on version {APP_VERSION}."}

        # Back up current file, then replace
        current = Path(__file__).resolve()
        backup = current.with_suffix(".py.bak")
        try:
            backup.write_text(current.read_text(encoding="utf-8"), encoding="utf-8")
            current.write_text(new_code, encoding="utf-8")
        except Exception as e:
            return {"ok": False, "error": f"Couldn't write update: {e}"}

        return {"ok": True, "version": new_ver,
                "message": f"Updated to {new_ver} (was {APP_VERSION}). Restart Jarvis to use the new version. Backup saved as jarvis.py.bak."}


def get_html() -> str:
    """Build the UI HTML. Returns a single string."""
    return r"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Jarvis</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.9/katex.min.css">
<script defer src="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.9/katex.min.js"></script>
<script defer src="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.9/contrib/auto-render.min.js"></script>
<style>
@import url('https://fonts.googleapis.com/css2?family=Chakra+Petch:wght@400;500;700&family=Inter:wght@400;500&display=swap');
*{box-sizing:border-box;margin:0;padding:0;}
:root{--accent:#1fd3c4;--bg:#04070a;--panel:rgba(255,255,255,.04);--border:rgba(31,211,196,.25);}
html,body{height:100%;overflow:hidden;}
body{font-family:'Chakra Petch',ui-monospace,monospace;color:#cfe8ea;
  background:radial-gradient(1200px 800px at 25% -10%,#0a2730,#060a0e 55%,#04070a);
  display:flex;flex-direction:column;}
.grain{position:fixed;inset:0;opacity:.035;pointer-events:none;z-index:0;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='3'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E");}

/* title bar */
.titlebar{position:relative;z-index:2;display:flex;align-items:center;gap:10px;padding:12px 16px;border-bottom:1px solid rgba(255,255,255,.05);-webkit-app-region:drag;}
.titlebar .dot{width:8px;height:8px;border-radius:50%;background:var(--accent);box-shadow:0 0 10px var(--accent);}
.titlebar h1{font-size:14px;letter-spacing:5px;font-weight:700;color:#eafcff;}
.titlebar .spacer{flex:1;}
.titlebar .iconbtn{-webkit-app-region:no-drag;width:30px;height:30px;border-radius:6px;border:none;background:transparent;color:#cfe8ea;cursor:pointer;font-size:16px;opacity:.6;transition:all .15s;}
.titlebar .iconbtn:hover{opacity:1;background:rgba(255,255,255,.06);}

/* main pane */
.app{position:relative;z-index:1;flex:1;display:flex;flex-direction:column;align-items:center;padding:16px 22px 18px;overflow:hidden;}

/* orb */
.orb-wrap{display:flex;justify-content:center;align-items:center;padding:8px 0 2px;}
.orb{position:relative;width:120px;height:120px;display:flex;align-items:center;justify-content:center;cursor:pointer;}
.core{width:64px;height:64px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#2af0df,#119aa0 60%,#0b5b63);box-shadow:0 0 28px rgba(31,211,196,.55),inset 0 0 16px rgba(255,255,255,.35);animation:breathe 3.4s ease-in-out infinite;}
.ring{position:absolute;border-radius:50%;border:1px solid rgba(31,211,196,.3);inset:0;animation:rot 18s linear infinite;}
.ring.b{inset:16px;animation-duration:13s;animation-direction:reverse;border-color:rgba(31,211,196,.2);}
body.awake .core{box-shadow:0 0 48px rgba(31,211,196,.95);animation:pulse .55s ease-in-out infinite;}
body.listening .core{background:radial-gradient(circle at 35% 30%,#7cf,#2a8 60%,#064);}
body.thinking .core{background:radial-gradient(circle at 35% 30%,#a78bfa,#6d28d9 60%,#2e1065);animation:pulse 1s ease-in-out infinite;}
@keyframes breathe{0%,100%{transform:scale(1)}50%{transform:scale(1.06)}}
@keyframes pulse{0%,100%{transform:scale(1)}50%{transform:scale(1.12)}}
@keyframes rot{to{transform:rotate(360deg)}}
.status{font-size:11px;letter-spacing:3px;text-transform:uppercase;opacity:.6;height:14px;margin:4px 0 10px;}

/* convo */
.convo{width:100%;flex:1;min-height:100px;overflow-y:auto;display:flex;flex-direction:column;gap:7px;padding:4px 2px;}
.b{padding:9px 13px;border-radius:11px;font-size:14px;line-height:1.5;max-width:88%;word-break:break-word;}
.me{align-self:flex-end;background:rgba(31,211,196,.14);border:1px solid rgba(31,211,196,.3);color:#eafcff;}
.ai{align-self:flex-start;background:var(--panel);border:1px solid rgba(255,255,255,.07);}
.action{align-self:flex-start;font-size:11px;opacity:.55;font-family:'Inter',sans-serif;padding-left:13px;font-style:italic;}

/* input */
.row{width:100%;display:flex;gap:8px;margin-top:8px;}
.row input{flex:1;padding:11px 13px;font-size:14px;font-family:inherit;color:#eafcff;background:rgba(255,255,255,.03);border:1px solid var(--border);border-radius:9px;outline:none;}
.row input:focus{border-color:var(--accent);}
.send{width:42px;background:var(--accent);color:#04161a;border:none;border-radius:9px;font-size:16px;cursor:pointer;font-weight:700;}
.row .mic{width:42px;background:transparent;color:#cfe8ea;border:1px solid var(--border);border-radius:9px;cursor:pointer;font-size:16px;}
.row .mic.on{background:var(--accent);color:#04161a;border-color:var(--accent);}

/* settings panel overlay */
.overlay{position:fixed;inset:0;z-index:10;background:rgba(4,7,10,.85);backdrop-filter:blur(8px);display:none;flex-direction:column;}
.overlay.open{display:flex;}
.overlay .head{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid rgba(255,255,255,.06);}
.overlay .head h2{font-size:14px;letter-spacing:4px;color:#eafcff;}
.overlay .head .close{margin-left:auto;background:transparent;border:none;color:#cfe8ea;font-size:20px;cursor:pointer;opacity:.6;}
.overlay .head .close:hover{opacity:1;}
.overlay .body{flex:1;overflow-y:auto;padding:18px;display:flex;flex-direction:column;gap:18px;}
.sect{display:flex;flex-direction:column;gap:8px;}
.sect h3{font-size:11px;letter-spacing:3px;text-transform:uppercase;color:var(--accent);opacity:.85;}
.sect p, .sect label{font-family:'Inter',sans-serif;font-size:13px;opacity:.75;line-height:1.55;}
.sect a{color:var(--accent);}
.field{display:flex;gap:8px;}
.field input[type=password],.field input[type=text]{flex:1;padding:10px 13px;font-size:13px;font-family:inherit;color:#eafcff;background:rgba(255,255,255,.04);border:1px solid var(--border);border-radius:8px;outline:none;}
.btn{padding:10px 16px;font-family:inherit;font-size:13px;background:var(--accent);color:#04161a;border:none;border-radius:8px;cursor:pointer;font-weight:700;}
.btn.ghost{background:transparent;border:1px solid var(--border);color:#cfe8ea;font-weight:400;}
.toggle{display:flex;align-items:center;justify-content:space-between;padding:8px 0;}
.toggle .lbl{font-family:'Inter',sans-serif;font-size:13px;}
.switch{position:relative;width:42px;height:22px;background:rgba(255,255,255,.1);border-radius:11px;cursor:pointer;transition:.15s;}
.switch.on{background:var(--accent);}
.switch::after{content:"";position:absolute;top:2px;left:2px;width:18px;height:18px;background:#fff;border-radius:50%;transition:.15s;}
.switch.on::after{left:22px;}
.slider{width:100%;}
.note{font-family:'Inter',sans-serif;font-size:12px;opacity:.5;line-height:1.55;}
.ok{color:#1fd3c4;font-size:12px;}
.err{color:#f97373;font-size:12px;}

::-webkit-scrollbar{width:6px;}
::-webkit-scrollbar-thumb{background:rgba(31,211,196,.3);border-radius:3px;}
::placeholder{color:rgba(207,232,234,.4);}
.katex-display{margin:.3em 0;}
</style></head>
<body>
<div class="grain"></div>

<div class="titlebar">
  <span class="dot"></span>
  <h1>J.A.R.V.I.S</h1>
  <span class="spacer"></span>
  <button class="iconbtn" id="settingsBtn" title="Settings">⚙</button>
</div>

<div class="app">
  <div class="orb-wrap"><div class="orb" id="orb"><div class="ring"></div><div class="ring b"></div><div class="core"></div></div></div>
  <div class="status" id="status">Standing by</div>
  <div class="convo" id="convo"></div>
  <div class="row">
    <button class="mic" id="micBtn" title="Push to talk">🎙</button>
    <input id="input" placeholder="Ask Jarvis anything…" autofocus>
    <button class="send" id="sendBtn" title="Send">➤</button>
  </div>
</div>

<!-- Settings panel -->
<div class="overlay" id="settings">
  <div class="head">
    <span class="dot" style="width:8px;height:8px;border-radius:50%;background:var(--accent);box-shadow:0 0 10px var(--accent);"></span>
    <h2>SETTINGS</h2>
    <button class="close" id="closeSettings">×</button>
  </div>
  <div class="body">
    <div class="sect">
      <h3>API Key</h3>
      <p>Free Gemini key from <a href="#" onclick="openExternal('https://aistudio.google.com')">aistudio.google.com</a>. Stored locally only.</p>
      <div class="field">
        <input type="password" id="keyInput" placeholder="AIza..." />
        <button class="btn" id="saveKey">Save</button>
      </div>
      <div id="keyMsg" class="note"></div>
    </div>

    <div class="sect">
      <h3>Voice</h3>
      <div class="toggle"><span class="lbl">Voice output (speak replies aloud)</span><div class="switch" id="voiceOutSw"></div></div>
      <div class="toggle"><span class="lbl">Wake word ("Jarvis")</span><div class="switch" id="wakeSw"></div></div>
      <label class="lbl">Voice
        <select id="voicePicker" style="width:100%;margin-top:6px;padding:9px 11px;font-family:inherit;font-size:13px;color:#eafcff;background:rgba(255,255,255,.04);border:1px solid var(--border);border-radius:8px;"></select>
      </label>
      <button class="btn ghost" id="previewVoice" style="align-self:flex-start;">▶ Preview voice</button>
      <label class="lbl">Speech rate <input type="range" min="0.7" max="1.5" step="0.02" id="rate" class="slider"></label>
      <label class="lbl">Speech pitch <input type="range" min="0.5" max="1.5" step="0.05" id="pitch" class="slider"></label>
      <p class="note">Wake word requires microphone permission. If your mic isn't picking up, click ⚙ → request mic again.</p>
      <button class="btn ghost" id="micReq">Request microphone access</button>
    </div>

    <div class="sect">
      <h3>Conversation</h3>
      <button class="btn ghost" id="clearChat">Clear conversation memory</button>
      <p class="note">Wipes the current chat context. Won't touch your apps or settings.</p>
    </div>

    <div class="sect">
      <h3>Updates</h3>
      <p>Pull the latest <code>jarvis.py</code> from a URL (typically a GitHub raw link). Your settings and apps.json are untouched. A backup of the current version is saved as <code>jarvis.py.bak</code>.</p>
      <div class="field">
        <input type="text" id="updateUrl" placeholder="https://raw.githubusercontent.com/..." />
        <button class="btn ghost" id="saveUpdateUrl">Set</button>
      </div>
      <button class="btn" id="checkUpdate" style="align-self:flex-start;">Check for updates</button>
      <div id="updateMsg" class="note"></div>
      <p class="note">Current version: <span id="versionLabel">—</span></p>
    </div>

    <div class="sect">
      <h3>About</h3>
      <p class="note">Powered by Google Gemini. Your apps are auto-detected from your PC. Edit <code>apps.json</code> in the install folder to add custom launchers; the <b>custom</b> section is never overwritten by detection.</p>
    </div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
const convo = $("convo");
let voiceOn = true, awake = false, busy = false, wakeOn = false, rate = 1.04, pitch = 0.85, voiceName = "";
let wakeRec = null;

function populateVoices(){
  if(!window.speechSynthesis) return;
  const sel = $("voicePicker");
  if(!sel) return;
  const vs = speechSynthesis.getVoices();
  // English-ish voices first, then others
  const en = vs.filter(v => /^en[-_]/i.test(v.lang));
  const other = vs.filter(v => !/^en[-_]/i.test(v.lang));
  const ordered = [...en, ...other];
  sel.innerHTML = '<option value="">(auto — pick a good one)</option>';
  for(const v of ordered){
    const opt = document.createElement("option");
    opt.value = v.name;
    opt.textContent = `${v.name}  —  ${v.lang}`;
    if(v.name === voiceName) opt.selected = true;
    sel.appendChild(opt);
  }
}

function setStatus(t){ $("status").textContent = t; }
function setMode(mode){
  document.body.classList.remove("awake","listening","thinking");
  if(mode) document.body.classList.add(mode);
}
function addBubble(role, text){
  const d = document.createElement("div");
  d.className = "b " + (role==="user"?"me":"ai");
  d.textContent = text;
  convo.appendChild(d); convo.scrollTop = convo.scrollHeight;
  if(role!=="user" && window.renderMathInElement){
    try{ renderMathInElement(d,{delimiters:[{left:"$$",right:"$$",display:true},{left:"$",right:"$",display:false}],throwOnError:false}); }catch(_){}
  }
}
function addAction(text){
  const d = document.createElement("div");
  d.className = "action";
  d.textContent = "› " + text;
  convo.appendChild(d); convo.scrollTop = convo.scrollHeight;
}

// ---- voice out (browser TTS) ----
function toSpeech(t){
  return (t||"").replace(/\$\$([^$]+)\$\$/g," $1 ").replace(/\$([^$]+)\$/g," $1 ")
    .replace(/\\frac\s*\{([^}]*)\}\s*\{([^}]*)\}/g," $1 over $2 ")
    .replace(/\\sqrt\s*\{([^}]*)\}/g," square root of $1 ")
    .replace(/\\int/g," the integral of ").replace(/\\sum/g," the sum of ").replace(/\\pi/g," pi ")
    .replace(/\\cdot|\\times/g," times ")
    .replace(/\^\s*\{?\s*2\s*\}?/g," squared ").replace(/\^\s*\{?\s*3\s*\}?/g," cubed ")
    .replace(/\^\s*\{?([^}\s]+)\}?/g," to the power $1 ").replace(/_\s*\{?([^}\s]+)\}?/g," sub $1 ")
    .replace(/\\,|\\;|\\!/g," ").replace(/\\[a-zA-Z]+/g," ").replace(/[{}]/g," ").replace(/\s+/g," ").trim();
}
function speak(t){
  if(!voiceOn || !window.speechSynthesis || !t) return;
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(toSpeech(t));
  u.rate = rate; u.pitch = pitch;
  const vs = speechSynthesis.getVoices();
  let v = null;
  if(voiceName){ v = vs.find(x => x.name === voiceName); }
  if(!v){ v = vs.find(x=>/daniel|arthur|google uk english male|microsoft (george|ryan|mark)/i.test(x.name)) || vs.find(x=>/en-GB/i.test(x.lang)) || vs[0]; }
  if(v) u.voice = v;
  speechSynthesis.speak(u);
}

// ---- ask the brain (via Python) ----
async function ask(text){
  busy = true; setMode("thinking"); setStatus("Thinking…");
  addBubble("user", text);
  try{
    const res = await pywebview.api.ask(text);
    (res.actions||[]).forEach(a => addAction(`${a.tool}: ${a.result}`));
    addBubble("assistant", res.reply || "Done.");
    speak(res.reply);
  }catch(e){
    addBubble("assistant", "Something went wrong.");
  }
  busy = false; setMode(wakeOn?"":""); setStatus(wakeOn?"Listening for wake…":"Standing by");
}
function send(text){
  const t = (text ?? $("input").value).trim();
  if(!t || busy) return;
  $("input").value="";
  ask(t);
}

// ---- voice in ----
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
function captureCommand(){
  if(!SR){ const m="Voice needs Chrome's speech support — you can type."; addBubble("assistant",m); speak(m); awake=false; setMode(""); return; }
  const rec = new SR(); rec.lang="en-US"; rec.interimResults=true; rec.continuous=false; rec.maxAlternatives=1;
  let finalText="", got=false, ended=false;
  setStatus("● Speak now"); setMode("listening");
  rec.onresult = e => {
    got = true;
    let interim="";
    for(let i=e.resultIndex;i<e.results.length;i++){
      const r=e.results[i];
      if(r.isFinal) finalText += r[0].transcript;
      else interim += r[0].transcript;
    }
    if(interim) setStatus("“"+interim.trim()+"”");
  };
  rec.onspeechend = () => { try{ rec.stop(); }catch(_){} };
  rec.onend = () => {
    if(ended) return; ended = true;
    setMode(""); awake=false;
    const said = finalText.trim();
    if(said){ send(said); }
    else { setStatus("Didn't catch that"); }
    if(wakeOn) startWake();
  };
  rec.onerror = ev => {
    if(ended) return; ended = true;
    setMode(""); awake=false;
    if(ev.error==="not-allowed" || ev.error==="service-not-allowed"){
      addBubble("assistant","Microphone is blocked. Open Settings → Request microphone access.");
    }
    setStatus(wakeOn?"Listening for wake…":"Standing by");
    if(wakeOn) startWake();
  };
  try{ beep(); }catch(_){}
  setTimeout(()=>{ try{ rec.start(); }catch(_){} }, 250);
  setTimeout(()=>{ if(!got && !ended) try{ rec.stop(); }catch(_){} }, 9000);
}
let _actx=null;
function beep(){
  try{
    _actx = _actx || new (window.AudioContext||window.webkitAudioContext)();
    const o=_actx.createOscillator(), g=_actx.createGain();
    o.frequency.value=880; o.connect(g); g.connect(_actx.destination);
    g.gain.setValueAtTime(0.0001,_actx.currentTime);
    g.gain.exponentialRampToValueAtTime(0.15,_actx.currentTime+0.02);
    g.gain.exponentialRampToValueAtTime(0.0001,_actx.currentTime+0.18);
    o.start(); o.stop(_actx.currentTime+0.2);
  }catch(_){}
}
function wake(){
  if(awake||busy) return;
  awake = true; setMode("awake");
  if(wakeRec) try{ wakeRec.stop(); }catch(_){}
  if(window.speechSynthesis) speechSynthesis.cancel();
  captureCommand();
}
function startWake(){
  if(!SR) return;
  wakeRec = new SR(); wakeRec.continuous=true; wakeRec.interimResults=true; wakeRec.lang="en-US";
  wakeRec.onresult = e => {
    const txt = Array.from(e.results).map(r=>r[0].transcript).join(" ").toLowerCase();
    if(txt.includes("jarvis")) wake();
  };
  wakeRec.onend = () => { if(wakeOn && !awake) try{ wakeRec.start(); }catch(_){} };
  wakeRec.onerror = ev => { if(ev.error==="not-allowed"){ wakeOn = false; $("wakeSw").classList.remove("on"); pywebview.api.update_setting("wake_word", false); } };
  try{ wakeRec.start(); setStatus("Listening for wake…"); }catch(_){}
}

// ---- settings ----
function openSettings(){ $("settings").classList.add("open"); }
function closeSettings(){ $("settings").classList.remove("open"); }
$("settingsBtn").onclick = openSettings;
$("closeSettings").onclick = closeSettings;

async function loadSettings(){
  const s = await pywebview.api.get_settings();
  voiceOn = s.voice_out; wakeOn = s.wake_word; rate = s.voice_rate; pitch = s.voice_pitch; voiceName = s.voice_name || "";
  $("voiceOutSw").classList.toggle("on", voiceOn);
  $("wakeSw").classList.toggle("on", wakeOn);
  $("rate").value = rate; $("pitch").value = pitch;
  if($("versionLabel")) $("versionLabel").textContent = s.version;
  if($("updateUrl")) $("updateUrl").value = s.update_url || "";
  populateVoices();
  if(!s.has_key){ openSettings(); $("keyMsg").innerHTML = '<span class="note">Add a Gemini key to get started.</span>'; }
  if(wakeOn) startWake();
}

$("voiceOutSw").onclick = () => { voiceOn = !voiceOn; $("voiceOutSw").classList.toggle("on", voiceOn); pywebview.api.update_setting("voice_out", voiceOn); if(!voiceOn && window.speechSynthesis) speechSynthesis.cancel(); };
$("wakeSw").onclick = () => {
  wakeOn = !wakeOn; $("wakeSw").classList.toggle("on", wakeOn); pywebview.api.update_setting("wake_word", wakeOn);
  if(wakeOn) startWake(); else { if(wakeRec) try{ wakeRec.stop(); }catch(_){} setStatus("Standing by"); }
};
$("rate").oninput = e => { rate = parseFloat(e.target.value); pywebview.api.update_setting("voice_rate", rate); };
$("pitch").oninput = e => { pitch = parseFloat(e.target.value); pywebview.api.update_setting("voice_pitch", pitch); };
$("saveKey").onclick = async () => {
  const v = $("keyInput").value.trim();
  if(!v) return;
  $("keyMsg").innerHTML = '<span class="note">Checking…</span>';
  const r = await pywebview.api.save_key(v);
  if(r.ok){ $("keyMsg").innerHTML = '<span class="ok">Key saved. Ready to go.</span>'; $("keyInput").value=""; }
  else { $("keyMsg").innerHTML = '<span class="err">'+r.error+'</span>'; }
};
$("clearChat").onclick = async () => { await pywebview.api.clear_chat(); convo.innerHTML=""; addBubble("assistant","Memory cleared. Fresh start."); };
$("voicePicker").onchange = e => { voiceName = e.target.value; pywebview.api.update_setting("voice_name", voiceName); };
$("previewVoice").onclick = () => { speak("Hello. I am Jarvis. This is what I sound like."); };
$("saveUpdateUrl").onclick = async () => {
  const u = $("updateUrl").value.trim();
  await pywebview.api.set_update_url(u);
  $("updateMsg").innerHTML = '<span class="ok">URL saved.</span>';
  setTimeout(() => $("updateMsg").innerHTML = "", 2500);
};
$("checkUpdate").onclick = async () => {
  $("updateMsg").innerHTML = '<span class="note">Checking…</span>';
  const r = await pywebview.api.check_for_updates();
  if(!r.ok){ $("updateMsg").innerHTML = '<span class="err">'+r.error+'</span>'; return; }
  if(r.no_change){ $("updateMsg").innerHTML = '<span class="ok">'+r.message+'</span>'; return; }
  $("updateMsg").innerHTML = '<span class="ok">'+r.message+'</span>';
};
$("micReq").onclick = async () => {
  try { await navigator.mediaDevices.getUserMedia({audio:true}); addBubble("assistant","Microphone granted."); }
  catch(e){ addBubble("assistant","Microphone denied."); }
};
function openExternal(url){ window.open(url, "_blank"); }

// ---- main wiring ----
$("sendBtn").onclick = () => send();
$("input").addEventListener("keydown", e => { if(e.key==="Enter") send(); });
$("orb").onclick = () => wake();
$("micBtn").onclick = () => wake();
if(window.speechSynthesis) speechSynthesis.onvoiceschanged = () => { speechSynthesis.getVoices(); populateVoices(); };
window.addEventListener("pywebviewready", () => {
  loadSettings();
  setTimeout(() => { addBubble("assistant", "Online. What are we doing?"); }, 200);
});
</script></body></html>"""


def main():
    try:
        import webview
    except ImportError:
        print("Missing dependency. Run:  pip install pywebview")
        sys.exit(1)

    api = Api()
    window = webview.create_window(
        "J.A.R.V.I.S",
        html=get_html(),
        js_api=api,
        width=520, height=760,
        min_size=(420, 600),
        background_color="#04070a",
        text_select=False,
    )
    # Let pywebview auto-pick its backend (works on stock Windows 10/11 without extras).
    # debug=False keeps the dev console hidden.
    try:
        webview.start(debug=False)
    except Exception as e:
        # Fallback: some Python builds need an explicit backend
        print(f"Default backend failed ({e}); trying edgechromium…")
        webview.start(gui="edgechromium", debug=False)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Write the crash to a log file AND pop up a Windows message box so you see it.
        import traceback
        err = traceback.format_exc()
        try:
            (HERE / "jarvis_crash.log").write_text(err, encoding="utf-8")
        except Exception:
            pass
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0,
                f"Jarvis hit an error and couldn't start.\n\n{e}\n\n"
                f"Full details saved to jarvis_crash.log in the Jarvis folder.",
                "Jarvis — crash report", 0x10)
        except Exception:
            # not Windows or ctypes failed — at least print
            print(err)
