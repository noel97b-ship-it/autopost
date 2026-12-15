"""Einmal auf dem PC ausführen. Sammelt die Anmeldungen und erzeugt daraus EINEN Text
für das GitHub-Secret AUTOPOST_GEHEIM. Braucht nur Python, keine Zusatzpakete.

Die JSON-Datei aus der Google Cloud (client_secret….json) darf in „Downloads“ liegen.
"""
import base64, getpass, glob, hashlib, http.server, json, os, secrets, subprocess, sys
import urllib.error, urllib.parse, urllib.request, webbrowser

HIER = os.path.dirname(os.path.abspath(__file__))
YT = ("https://www.googleapis.com/auth/youtube.upload "
      "https://www.googleapis.com/auth/youtube.readonly")
DRIVE = "https://www.googleapis.com/auth/drive"


def hole(url, daten=None, token=None):
    req = urllib.request.Request(url, urllib.parse.urlencode(daten).encode() if daten else None)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(e.read().decode(errors="replace")[:400])


def google_login(client, scope):
    antwort = {}
    status, pruef = secrets.token_urlsafe(16), secrets.token_urlsafe(48)

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state") == [status]:
                antwort.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("Fertig. Du kannst diesen Tab schließen.".encode())

        def log_message(self, *a):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), H) as s:
        ziel = f"http://127.0.0.1:{s.server_port}"
        ch = base64.urlsafe_b64encode(hashlib.sha256(pruef.encode()).digest()).rstrip(b"=").decode()
        webbrowser.open("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
            "client_id": client["client_id"], "redirect_uri": ziel, "response_type": "code",
            "scope": scope, "access_type": "offline", "prompt": "consent select_account",
            "state": status, "code_challenge": ch, "code_challenge_method": "S256"}))
        while not antwort:
            s.handle_request()
    if "code" not in antwort:
        raise RuntimeError(f"Google meldet: {antwort.get('error')}")
    t = hole("https://oauth2.googleapis.com/token", {
        "client_id": client["client_id"], "client_secret": client["client_secret"],
        "code": antwort["code"], "code_verifier": pruef, "grant_type": "authorization_code",
        "redirect_uri": ziel})
    fehlt = [x for x in scope.split() if x not in t.get("scope", "").split()]
    if fehlt:
        raise RuntimeError("Es wurden nicht alle Häkchen gesetzt. Bitte alle Zugriffe erlauben.")
    return t


def wiederhole(titel, tu):
    while True:
        print(f"\n=== {titel} ===")
        try:
            return tu()
        except (RuntimeError, OSError, KeyError) as e:
            print(f"Hat nicht geklappt: {e}")
            if input("Nochmal versuchen? (j/n) ").strip().lower() != "j":
                sys.exit("Abgebrochen. Es wurde nichts gespeichert.")


def finde_client():
    """Sucht die JSON-Datei des Google-Projekts AutoPost hier und in den Downloads."""
    for ordner in (HIER, os.path.dirname(HIER), os.path.join(os.path.expanduser("~"), "Downloads")):
        for pfad in glob.glob(os.path.join(glob.escape(ordner), "client_secret*.json")):
            try:
                with open(pfad, encoding="utf-8") as f:
                    c = json.load(f).get("installed", {})
            except (OSError, ValueError):
                continue
            if c.get("project_id") == "autopost-517817":
                return c
    return None


def main():
    with open(os.path.join(HIER, "kanaele.json"), encoding="utf-8") as f:
        kanaele = json.load(f)["kanaele"]
    client = finde_client()
    if not client:
        sys.exit("Die Datei client_secret….json von Google fehlt. Sie muss in „Downloads“ oder in diesem Ordner liegen.")

    g = {"client_id": client["client_id"], "client_secret": client["client_secret"],
         "youtube": {}}

    def drive():
        input("Enter drücken, dann im Browser das Google-Konto wählen, in dem dein Drive liegt.")
        return google_login(client, DRIVE)["refresh_token"]
    g["drive"] = wiederhole("Google Drive", drive)

    for k in kanaele:
        def yt():
            input(f"Enter drücken, dann im Browser den YouTube-Kanal {k['name']} wählen.")
            t = google_login(client, YT)
            r = hole("https://www.googleapis.com/youtube/v3/channels?part=id,snippet&mine=true",
                     token=t["access_token"])
            da = [(i["id"], i["snippet"]["title"]) for i in r.get("items", [])]
            if k["youtube"] not in [i for i, _ in da]:
                raise RuntimeError(f"Das war {', '.join(n for _, n in da) or 'kein Kanal'}, "
                                   f"gebraucht wird {k['name']}.")
            print("Passt.")
            return t["refresh_token"]
        g["youtube"][k["name"]] = wiederhole(f"YouTube: {k['name']}", yt)

    def ig():
        t = getpass.getpass("Meta-Zugriffstoken einfügen (Rechtsklick, bleibt unsichtbar), dann Enter: ").strip()
        for k in kanaele:
            if not k["instagram_id"]:
                print(f"{k['name']}: noch nicht mit Meta verbunden, wird übersprungen.")
                continue
            r = hole(f"https://graph.facebook.com/v25.0/{k['instagram_id']}?fields=username", token=t)
            if r["username"].lower() != k["instagram"].lower():
                raise RuntimeError(f"Die ID von {k['name']} gehört zu @{r['username']}.")
            print(f"@{r['username']} passt.")
        return t
    g["instagram"] = wiederhole("Instagram (ein Token für alle Konten)", ig)

    text = base64.b64encode(json.dumps(g).encode()).decode()
    try:
        subprocess.run(["clip"], input=text.encode("ascii"), check=True)
    except (OSError, subprocess.CalledProcessError):
        pfad = os.path.join(HIER, "geheim.txt")
        with open(pfad, "w") as f:
            f.write(text)
        print(f"\nZwischenablage ging nicht. Der Text steht in {pfad}. Nach dem Einfügen löschen.")
    else:
        print("\nFertig. Der Text ist jetzt in der Zwischenablage.")
    print("Bei GitHub als Secret AUTOPOST_GEHEIM einfügen. Nie in einen Chat kopieren.")


if __name__ == "__main__":
    main()
